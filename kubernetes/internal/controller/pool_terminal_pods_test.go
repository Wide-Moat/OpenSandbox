// Copyright 2025 The OpenSandbox Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"sort"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"

	sandboxv1alpha1 "github.com/alibaba/OpenSandbox/sandbox-k8s/apis/sandbox/v1alpha1"
	controllerutils "github.com/alibaba/OpenSandbox/sandbox-k8s/internal/utils/controller"
	"github.com/alibaba/OpenSandbox/sandbox-k8s/internal/utils/expectations"
)

// A warm pod whose node went away comes back in phase Failed (or Succeeded). It
// is never Ready again, so it can never be allocated; if the pool still counts
// it, a pool whose whole buffer died with one node reports total=bufferMax,
// available=0, and creates nothing. Seen on 2026-12-10: three Failed pods per
// pool after a node reboot, both pools empty until the pods were deleted by hand.

func terminalTestPod(name string, phase corev1.PodPhase, created time.Time) *corev1.Pod {
	pod := stabilityTestPod(name, false, created)
	pod.Status.Phase = phase
	return pod
}

func terminalTestPool(bufferMin, bufferMax int32, maxUnavailable intstr.IntOrString) *sandboxv1alpha1.Pool {
	pool := stabilityTestPool(maxUnavailable)
	pool.Spec.CapacitySpec.BufferMin = bufferMin
	pool.Spec.CapacitySpec.BufferMax = bufferMax
	pool.Spec.CapacitySpec.PoolMax = 24
	pool.Spec.Template = &corev1.PodTemplateSpec{
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "sandbox", Image: "sandbox:test"}}},
	}
	return pool
}

func resetScaleExpectations(t *testing.T) {
	t.Helper()
	poolScaleExpectations = expectations.NewScaleExpectations()
	t.Cleanup(func() { poolScaleExpectations = expectations.NewScaleExpectations() })
}

// livePodNames lists the pods that still exist in the fake API server and are not
// being deleted: what the next reconcile would see.
func livePodNames(t *testing.T, r *PoolReconciler) []string {
	t.Helper()
	var podList corev1.PodList
	if err := r.List(context.Background(), &podList); err != nil {
		t.Fatal(err)
	}
	names := make([]string, 0, len(podList.Items))
	for _, pod := range podList.Items {
		if pod.DeletionTimestamp.IsZero() {
			names = append(names, pod.Name)
		}
	}
	sort.Strings(names)
	return names
}

func scaleWith(t *testing.T, r *PoolReconciler, pool *sandboxv1alpha1.Pool, pods []*corev1.Pod) {
	t.Helper()
	idle := make([]string, 0, len(pods))
	for _, pod := range pods {
		idle = append(idle, pod.Name)
	}
	if _, err := r.scalePool(context.Background(), pool, &scaleArgs{
		pods: pods, totalPodCnt: int32(len(pods)), idlePods: idle,
	}); err != nil {
		t.Fatalf("scalePool() error = %v", err)
	}
}

func objectsOf(pods []*corev1.Pod) []client.Object {
	objects := make([]client.Object, 0, len(pods))
	for _, pod := range pods {
		objects = append(objects, pod)
	}
	return objects
}

func TestWM37ReplacesTerminalPods(t *testing.T) {
	for _, phase := range []corev1.PodPhase{corev1.PodFailed, corev1.PodSucceeded} {
		t.Run(string(phase), func(t *testing.T) {
			resetScaleExpectations(t)
			now := time.Now()
			pods := []*corev1.Pod{
				terminalTestPod("dead-1", phase, now.Add(-3*time.Hour)),
				terminalTestPod("dead-2", phase, now.Add(-2*time.Hour)),
				terminalTestPod("dead-3", phase, now.Add(-time.Hour)),
			}
			r := stabilityTestReconciler(t, objectsOf(pods)...)
			pool := terminalTestPool(3, 3, intstr.FromInt(3))

			scaleWith(t, r, pool, pods)

			live := livePodNames(t, r)
			for _, name := range live {
				if name == "dead-1" || name == "dead-2" || name == "dead-3" {
					t.Errorf("terminal pod %s still exists; a %s pod can never be allocated and must be deleted", name, phase)
				}
			}
			if len(live) != 3 {
				t.Fatalf("live pods = %v, want 3 new pods replacing the %s ones", live, phase)
			}
		})
	}
}

// The production pool has maxUnavailable 2 and three dead pods. The dead pods
// must not count as "not ready" against that budget, or the pool creates
// nothing until they are gone. maxUnavailable bounds available capacity going
// away, and a dead pod holds none, so all three are deleted in the same pass
// (upstream alibaba/OpenSandbox#2658 settled on the same rule).
func TestWM37TerminalPodsDoNotConsumeUnavailableBudget(t *testing.T) {
	resetScaleExpectations(t)
	now := time.Now()
	pods := []*corev1.Pod{
		terminalTestPod("dead-1", corev1.PodFailed, now.Add(-3*time.Hour)),
		terminalTestPod("dead-2", corev1.PodFailed, now.Add(-2*time.Hour)),
		terminalTestPod("dead-3", corev1.PodFailed, now.Add(-time.Hour)),
	}
	r := stabilityTestReconciler(t, objectsOf(pods)...)
	pool := terminalTestPool(3, 3, intstr.FromInt(2))

	scaleWith(t, r, pool, pods)

	created, dead := 0, 0
	for _, name := range livePodNames(t, r) {
		switch name {
		case "dead-1", "dead-2", "dead-3":
			dead++
		default:
			created++
		}
	}
	if created != 2 {
		t.Errorf("created = %d, want 2 (maxUnavailable), even with 3 dead pods present", created)
	}
	if dead != 0 {
		t.Errorf("dead pods left = %d, want 0: a dead pod is not available capacity, so maxUnavailable does not throttle its deletion", dead)
	}
}

// A dead pod holds no slot: with PoolMax equal to the buffer, the replacements
// must fit in the same pass instead of waiting for the dead pods to disappear.
func TestWM37TerminalPodsDoNotHoldPoolMax(t *testing.T) {
	resetScaleExpectations(t)
	now := time.Now()
	pods := []*corev1.Pod{
		terminalTestPod("dead-1", corev1.PodFailed, now),
		terminalTestPod("dead-2", corev1.PodFailed, now),
		terminalTestPod("dead-3", corev1.PodFailed, now),
	}
	r := stabilityTestReconciler(t, objectsOf(pods)...)
	pool := terminalTestPool(3, 3, intstr.FromInt(3))
	pool.Spec.CapacitySpec.PoolMax = 3

	scaleWith(t, r, pool, pods)

	live := livePodNames(t, r)
	for _, name := range live {
		if name == "dead-1" || name == "dead-2" || name == "dead-3" {
			t.Fatalf("live pods = %v: terminal pod %s still there", live, name)
		}
	}
	if len(live) != 3 {
		t.Fatalf("live pods = %v, want 3 replacements within PoolMax 3", live)
	}
}

// A pod still allocated to a sandbox is not the pool's to delete, even if it
// is terminal: the sandbox fails and releases it through its own lifecycle.
func TestWM37KeepsAllocatedTerminalPods(t *testing.T) {
	resetScaleExpectations(t)
	now := time.Now()
	dead := terminalTestPod("dead-allocated", corev1.PodFailed, now)
	r := stabilityTestReconciler(t, dead)
	pool := terminalTestPool(0, 0, intstr.FromInt(3))

	if _, err := r.scalePool(context.Background(), pool, &scaleArgs{
		pods: []*corev1.Pod{dead}, totalPodCnt: 1, allocatedCnt: 1, idlePods: nil,
	}); err != nil {
		t.Fatal(err)
	}
	live := livePodNames(t, r)
	if len(live) != 1 || live[0] != "dead-allocated" {
		t.Fatalf("live pods = %v, want the allocated pod kept", live)
	}
}

// Negative: a healthy buffer is left alone.
func TestWM37LeavesReadyBufferAlone(t *testing.T) {
	resetScaleExpectations(t)
	now := time.Now()
	pods := []*corev1.Pod{
		stabilityTestPod("ready-1", true, now),
		stabilityTestPod("ready-2", true, now),
		stabilityTestPod("ready-3", true, now),
	}
	r := stabilityTestReconciler(t, objectsOf(pods)...)
	pool := terminalTestPool(3, 3, intstr.FromInt(3))

	scaleWith(t, r, pool, pods)

	want := []string{"ready-1", "ready-2", "ready-3"}
	got := livePodNames(t, r)
	if len(got) != len(want) {
		t.Fatalf("live pods = %v, want exactly %v: nothing created, nothing deleted", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("live pods = %v, want %v", got, want)
		}
	}
}

// A pod on a node that stopped reporting keeps phase Running with Ready=False
// (kubectl shows Unknown). It may come back when the node does, and Kubernetes'
// own taint eviction deletes it after the toleration expires; the pool must not
// delete it early. Only the terminal phases are the pool's to clean up.
func TestWM37DoesNotDeleteNotReadyRunningPods(t *testing.T) {
	resetScaleExpectations(t)
	now := time.Now()
	pods := []*corev1.Pod{
		terminalTestPod("lost-1", corev1.PodRunning, now),
		terminalTestPod("lost-2", corev1.PodRunning, now),
		terminalTestPod("lost-3", corev1.PodRunning, now),
	}
	r := stabilityTestReconciler(t, objectsOf(pods)...)
	pool := terminalTestPool(3, 3, intstr.FromInt(3))

	scaleWith(t, r, pool, pods)

	lost := 0
	for _, name := range livePodNames(t, r) {
		if name == "lost-1" || name == "lost-2" || name == "lost-3" {
			lost++
		}
	}
	if lost != 3 {
		t.Fatalf("not-ready Running pods left = %d, want 3; they are not terminal", lost)
	}
}

// Defensive: scalePool's inputs come from several paths, and none is meant to
// name an idle terminal pod for deletion too - but if one ever does, the pod is
// deleted once, not twice. A second delete gets NotFound and observes the delete
// expectation the first one set, so the pool would treat the deletion as done
// before the informer has seen it.
func TestWM37DeletesTerminalPodOnce(t *testing.T) {
	resetScaleExpectations(t)
	now := time.Now()
	dead := terminalTestPod("dead-1", corev1.PodFailed, now)
	r := stabilityTestReconciler(t, dead)
	pool := terminalTestPool(0, 0, intstr.FromInt(3))
	recorder := r.Recorder.(*record.FakeRecorder)

	if _, err := r.scalePool(context.Background(), pool, &scaleArgs{
		pods: []*corev1.Pod{dead}, totalPodCnt: 1, idlePods: []string{"dead-1"}, toDeletePods: []string{"dead-1"},
	}); err != nil {
		t.Fatal(err)
	}
	if live := livePodNames(t, r); len(live) != 0 {
		t.Fatalf("live pods = %v, want the terminal pod deleted", live)
	}
	if n := len(recorder.Events); n != 1 {
		t.Fatalf("events = %d, want exactly one delete event", n)
	}
	pending := poolScaleExpectations.GetExpectations(controllerutils.GetControllerKey(pool))[expectations.Delete]
	if !pending.Has("dead-1") {
		t.Fatalf("delete expectation for dead-1 was cleared by a duplicate delete; want it pending until the informer observes the pod gone")
	}
}

// The incident end to end through reconcilePool: a Pool on the current revision
// whose three idle warm pods are Failed, nothing allocated. After one reconcile
// the dead pods are gone and the first replacements exist. (Status.Available was
// already 0 before the fix - a Failed pod is never Ready - so it is not asserted.)
func TestWM37ReconcileRefillsBufferOfFailedPods(t *testing.T) {
	resetScaleExpectations(t)
	pool := terminalTestPool(3, 3, intstr.FromInt(2))
	revision, err := (&PoolReconciler{}).calculateRevision(pool)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	pods := make([]*corev1.Pod, 0, 3)
	for _, name := range []string{"dead-1", "dead-2", "dead-3"} {
		pod := terminalTestPod(name, corev1.PodFailed, now.Add(-time.Hour))
		pod.Labels = map[string]string{labelPoolName: pool.Name, labelPoolRevision: revision}
		pods = append(pods, pod)
	}
	r := stabilityTestReconciler(t, append(objectsOf(pods), pool)...)
	r.Allocator = &stabilityAllocator{stubAllocator: &stubAllocator{podAllocation: map[string]string{}}}

	if _, err := r.reconcilePool(context.Background(), pool, nil, pods, 3); err != nil {
		t.Fatal(err)
	}

	live := livePodNames(t, r)
	for _, name := range live {
		if name == "dead-1" || name == "dead-2" || name == "dead-3" {
			t.Errorf("terminal pod %s survived the reconcile", name)
		}
	}
	if len(live) != 2 {
		t.Errorf("live pods = %v, want 2 replacements in the first pass (maxUnavailable 2)", live)
	}
}
