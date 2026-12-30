"""Monitor and transport contract tests without tmux or real harnesses."""

from dataclasses import replace
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
try:
    from agent_state.adapters.unix_ingress import (
        MAX_FRAME_BYTES, MonitorAlreadyRunning, UnixIngress, endpoint_for, send_observation,
    )
    from agent_state.monitor import Monitor
    from agent_state.ports import LaunchKey, LaunchRegistration, ObservationEnvelope, ProbeProfile, ServerInstance
    from agent_state.reducer import AttentionKind, Blocker, Observation, ObservationKind as Kind, Phase
finally:
    sys.path.pop(0)


SERVER = ServerInstance("/tmp/test-tmux", 123, 456)
KEY = LaunchKey(SERVER, "%0", "launch-1")
LAUNCH = LaunchRegistration(KEY, "codex", 1234, "start", "/dev/tty1")


class FakeTmux:
    def __init__(self):
        self.live = {KEY: LAUNCH}
        self.selected = set()
        self.published = {}
        self.active = True
        self.retired = []

    def list_live(self):
        return tuple(self.live.values())

    def retire(self, key):
        self.retired.append(key)
        return self.live.pop(key, None) is not None

    def renew_lease(self, server, generation):
        self.generation = generation
        return self.active and server == SERVER

    def selected_launches(self):
        return self.selected

    def publish(self, status):
        if status.launch not in self.live:
            return False
        self.published[status.launch] = status
        return True


class RecordingAttention:
    def __init__(self):
        self.events = []

    def notify(self, launch, event):
        self.events.append((launch, event))


def event(kind, turn=None, *, key=KEY, session=None):
    return ObservationEnvelope(key, Observation(kind, turn), session_id=session)


def session_start(session):
    return ObservationEnvelope(KEY, session_id=session, bind_session=True)


class RecordingProbe:
    def __init__(self, observations=()):
        self.requests = []
        self.observations = observations

    def sample(self, request):
        self.requests.append(request)
        return self.observations


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.tmux = FakeTmux()
        self.attention = RecordingAttention()
        self.monitor = self.new_monitor("generation-1")
        self.assertTrue(self.monitor.tick())

    def new_monitor(self, generation, **kwargs):
        return Monitor(SERVER, generation, self.tmux, self.tmux, self.tmux,
                       attention=self.attention, clock=lambda: self.now, **kwargs)

    def test_session_rebind_and_delayed_native_turns_cannot_change_current_state(self):
        self.monitor.submit(session_start("old"))
        self.monitor.submit(event(Kind.TURN_STARTED, "old-turn", session="old"))
        self.monitor.submit(session_start("new"))
        self.monitor.submit(event(Kind.TURN_STARTED, "turn-1", session="new"))
        self.monitor.submit(event(Kind.TURN_STARTED, "turn-2", session="new"))
        self.monitor.submit(session_start("old"))
        self.monitor.submit(event(Kind.TURN_STARTED, "old-turn", session="old"))
        self.monitor.submit(event(Kind.TURN_STARTED, "turn-1", session="new"))
        self.monitor.submit(event(Kind.COMPLETION_CONFIRMED, "turn-2", session="new"))
        self.assertEqual(self.tmux.published[KEY].phase, Phase.IDLE)
        self.assertEqual(self.tmux.published[KEY].conversation_id, "new")
        self.assertEqual([item.turn_id for _, item in self.attention.events], ["turn-2"])

    def test_restart_publishes_a_quiet_baseline_and_ignores_an_orphan_completion(self):
        self.monitor.submit(event(Kind.TURN_STARTED, "turn-1"))
        self.monitor.submit(event(Kind.COMPLETION_CONFIRMED, "turn-1"))
        replacement = self.new_monitor("generation-2")
        self.assertTrue(replacement.tick())
        self.assertEqual(self.tmux.published[KEY].generation, "generation-2")
        self.assertEqual(self.tmux.published[KEY].phase, Phase.UNKNOWN)
        self.assertFalse(self.tmux.published[KEY].needs_attention)
        replacement.submit(event(Kind.COMPLETION_CONFIRMED, "turn-1"))
        self.assertEqual(len(self.attention.events), 1)

    def test_replacement_launch_is_discovered_and_old_token_cannot_alert(self):
        self.monitor.submit(event(Kind.TURN_STARTED, "turn-1"))
        replacement = replace(KEY, token="launch-2")
        del self.tmux.live[KEY]
        self.tmux.live[replacement] = replace(LAUNCH, key=replacement)
        self.monitor.submit(event(Kind.COMPLETION_CONFIRMED, "turn-1"))
        self.assertEqual(self.attention.events, [])
        self.monitor.submit(event(Kind.TURN_STARTED, "new", key=replacement))
        self.assertEqual(self.tmux.published[replacement].phase, Phase.WORKING)
        self.assertIn(KEY, self.tmux.retired)

    def test_selected_completion_is_acknowledged_before_publish(self):
        self.monitor.submit(event(Kind.TURN_STARTED, "turn-1"))
        self.tmux.selected.add(KEY)
        self.monitor.submit(event(Kind.COMPLETION_CONFIRMED, "turn-1"))
        self.assertFalse(self.tmux.published[KEY].needs_attention)
        self.assertEqual(self.attention.events, [])

    def test_candidate_only_profile_samples_on_next_tick_and_expires_ambiguity(self):
        probe = RecordingProbe()
        self.monitor.probes["codex"] = ProbeProfile(probe, stale_after_seconds=3)
        self.monitor.submit(event(Kind.TURN_STARTED, "turn"))
        self.monitor.tick()
        self.assertEqual(probe.requests, [])

        self.monitor.submit(event(Kind.COMPLETION_CANDIDATE, "turn"))
        self.assertEqual(probe.requests, [])
        self.monitor.tick()
        self.assertEqual(len(probe.requests), 1)
        self.assertTrue(probe.requests[-1].snapshot.completion_pending)

        self.now = 1
        self.monitor.tick()
        self.assertEqual(len(probe.requests), 2)
        self.assertEqual(self.tmux.published[KEY].phase, Phase.WORKING)

        self.now = 3
        self.monitor.tick()
        self.assertEqual(len(probe.requests), 2)
        self.assertEqual(self.tmux.published[KEY].phase, Phase.UNKNOWN)
        self.assertEqual(self.attention.events, [])

    def test_turnless_hint_can_probe_a_new_session_and_late_old_session_hint_cannot(self):
        probe = RecordingProbe()
        self.monitor.probes["codex"] = ProbeProfile(probe)
        self.monitor.submit(session_start("old"))
        self.monitor.submit(session_start("new"))
        self.monitor.submit(event(Kind.TURN_STARTED, "new-turn", session="new"))
        baseline = self.monitor.probe_request(KEY).snapshot
        self.monitor.submit(ObservationEnvelope(KEY, session_id="old", reconcile=True))
        self.monitor.tick()
        self.assertEqual(probe.requests, [])
        self.monitor.submit(ObservationEnvelope(KEY, session_id="new", reconcile=True))
        self.monitor.tick()
        self.assertEqual([request.snapshot for request in probe.requests], [baseline])
        self.assertEqual(probe.requests[0].session_id, "new")
        self.assertEqual(self.monitor.probe_request(KEY).snapshot, baseline)
        self.assertEqual(self.attention.events, [])

    def test_prolonged_missing_periodic_evidence_degrades_without_a_candidate(self):
        probe = RecordingProbe()
        self.monitor.probes["codex"] = ProbeProfile(probe, interval_seconds=1, stale_after_seconds=3)
        self.monitor.submit(event(Kind.TURN_STARTED, "turn"))
        self.monitor.tick()
        self.now = 2
        self.monitor.tick()
        self.assertEqual(self.tmux.published[KEY].phase, Phase.WORKING)
        self.now = 3
        self.monitor.tick()
        self.assertEqual(self.tmux.published[KEY].phase, Phase.UNKNOWN)
        self.assertFalse(self.tmux.published[KEY].needs_attention)
        self.assertEqual(self.attention.events, [])

        self.now = 4
        probe.observations = (Observation(Kind.WORKING_OBSERVED, "turn"),)
        self.monitor.tick()
        self.assertEqual(self.tmux.published[KEY].phase, Phase.WORKING)

    def test_weak_hint_only_displays_on_unknown_and_never_emits_attention(self):
        hint = Observation(Kind.EVIDENCE_INCONCLUSIVE, uncertainty_reason="possible_blocker")
        probe = RecordingProbe((hint,))
        self.monitor.probes["codex"] = ProbeProfile(probe, interval_seconds=1, stale_after_seconds=3)
        self.monitor.submit(event(Kind.TURN_STARTED, "turn"))
        self.monitor.tick()
        self.assertEqual(self.tmux.published[KEY].phase, Phase.WORKING)
        self.assertIsNone(self.tmux.published[KEY].reason)
        self.now = 3
        self.monitor.tick()
        self.assertEqual(self.tmux.published[KEY].phase, Phase.UNKNOWN)
        self.assertEqual(self.tmux.published[KEY].reason, "possible_blocker")
        self.assertFalse(self.tmux.published[KEY].needs_attention)
        self.assertEqual(self.attention.events, [])

        self.now = 4
        probe.observations = (Observation(Kind.EVIDENCE_INCONCLUSIVE),)
        self.monitor.tick()
        self.assertIsNone(self.tmux.published[KEY].reason)
        self.assertEqual(self.tmux.published[KEY].phase, Phase.UNKNOWN)
        self.assertEqual(self.attention.events, [])

    def test_healthy_hook_driven_work_does_not_expire(self):
        probe = RecordingProbe()
        self.monitor.probes["codex"] = ProbeProfile(probe)
        self.monitor.submit(event(Kind.TURN_STARTED, "turn"))
        self.now = 999
        self.monitor.tick()
        self.assertEqual(self.tmux.published[KEY].phase, Phase.WORKING)
        self.assertEqual(probe.requests, [])
        self.assertEqual(self.attention.events, [])

    def test_periodic_panes_share_a_bounded_probe_batch(self):
        probe = RecordingProbe()
        self.monitor.probes["codex"] = ProbeProfile(probe, interval_seconds=1)
        keys = [KEY] + [replace(KEY, pane_id=f"%{index}") for index in range(1, 8)]
        for key in keys[1:]:
            self.tmux.live[key] = replace(LAUNCH, key=key)
        no_probe = replace(KEY, pane_id="%8")
        self.tmux.live[no_probe] = replace(LAUNCH, key=no_probe, harness="pi")
        for index in range(4):
            self.now = index
            self.monitor.tick()
            self.assertEqual(len(probe.requests), (index + 1) * 4)
        self.assertEqual([request.launch.key for request in probe.requests], keys * 2)

    def test_open_blocker_rechecks_after_approval_without_changing_the_selected_pane(self):
        blocker = Blocker("dialog", "permission")
        self.monitor.submit(ObservationEnvelope(
            KEY, Observation(Kind.BLOCKER_CONFIRMED, blocker=blocker),
        ))
        for index in range(1, 18):
            key = replace(KEY, pane_id=f"%{index}")
            self.tmux.live[key] = replace(LAUNCH, key=key)
        self.tmux.selected.add(KEY)
        probe = RecordingProbe()
        self.monitor.probes["codex"] = ProbeProfile(probe, interval_seconds=1)
        self.monitor.tick()
        self.assertTrue(self.tmux.published[KEY].needs_attention)

        class ResolvedProbe(RecordingProbe):
            def sample(self, request):
                super().sample(request)
                if request.launch.key == KEY:
                    return (Observation(Kind.BLOCKER_DISMISSED, blocker=blocker),
                            Observation(Kind.EDITOR_OBSERVED))
                return ()

        resolved = ResolvedProbe()
        self.monitor.probes["codex"] = ProbeProfile(resolved, interval_seconds=1)
        self.now = 1
        self.monitor.tick()
        self.assertEqual(self.tmux.selected, {KEY})
        self.assertEqual(self.tmux.published[KEY].phase, Phase.IDLE)
        self.assertFalse(self.tmux.published[KEY].needs_attention)
        self.assertTrue(any(request.launch.key != KEY for request in resolved.requests))

    def test_tick_stops_when_server_instance_is_unavailable(self):
        self.tmux.active = False
        self.assertFalse(self.monitor.tick())

    def test_optional_probe_uses_the_same_monitor_and_preserves_revision_guard(self):
        monitor = self.new_monitor("probe")
        monitor.tick()
        request = monitor.probe_request(KEY)
        monitor.submit(event(Kind.TURN_STARTED, "turn-1"))
        monitor.accept_probe(request, (Observation(Kind.COMPLETION_CONFIRMED, "turn-1"),))
        self.assertEqual(self.tmux.published[KEY].phase, Phase.WORKING)

        class Probe:
            def sample(self, request):
                return (Observation(Kind.COMPLETION_CONFIRMED, request.snapshot.turn_id),)

        monitor.probes["codex"] = ProbeProfile(Probe(), interval_seconds=1)
        monitor.tick()
        self.assertEqual(self.tmux.published[KEY].source, "probe")
        self.assertEqual(self.attention.events[0][1].kind, AttentionKind.COMPLETION)


class Receiver:
    def __init__(self):
        self.events = []

    def submit(self, message):
        self.events.append(message)


@unittest.skipUnless(os.environ.get("AGENT_STATE_TEST_TMUX") == "1",
                     "set AGENT_STATE_TEST_TMUX=1 to use private Unix sockets")
class UnixIngressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-", dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.endpoint = endpoint_for(SERVER, self.temp.name)
        self.receiver = Receiver()

    def test_absent_monitor_is_a_quiet_failure(self):
        self.assertFalse(send_observation(self.endpoint, event(Kind.TURN_STARTED, "turn-1")))

    def test_singleton_lock_and_stale_socket_recovery(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(self.endpoint))
        with UnixIngress(self.endpoint, self.receiver) as ingress:
            with self.assertRaises(MonitorAlreadyRunning):
                with UnixIngress(self.endpoint, self.receiver):
                    self.fail("a second listener acquired the lock")
            base = event(Kind.TURN_STARTED, "turn-1")
            message = replace(base, observation=replace(base.observation, turn_evidence_key="a" * 64))
            self.assertTrue(send_observation(self.endpoint, message))
            for _ in range(4):
                ingress.poll(0.05)
            self.assertEqual(self.receiver.events, [message])
            hint = ObservationEnvelope(KEY, session_id="root", reconcile=True)
            self.assertTrue(send_observation(self.endpoint, hint))
            for _ in range(4):
                ingress.poll(0.05)
            self.assertEqual(self.receiver.events, [message, hint])
        self.assertFalse(self.endpoint.exists())

    def test_reentering_a_closed_listener_does_not_remove_the_current_endpoint(self):
        previous = UnixIngress(self.endpoint, self.receiver)
        with previous:
            pass
        with UnixIngress(self.endpoint, self.receiver):
            with self.assertRaises(MonitorAlreadyRunning):
                with previous:
                    self.fail("a previous listener acquired the active lock")
            self.assertTrue(self.endpoint.is_socket())

    def test_bad_and_oversized_frames_do_not_starve_valid_clients(self):
        now = [0.0]
        with UnixIngress(self.endpoint, self.receiver, clock=lambda: now[0]) as ingress:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stalled:
                stalled.connect(str(self.endpoint))
                stalled.sendall(b"{")
                for payload in (b"malformed\n", b"x" * (MAX_FRAME_BYTES + 1)):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.connect(str(self.endpoint))
                        client.sendall(payload)
                    ingress.poll(0)
                message = event(Kind.TURN_STARTED, "turn-1")
                self.assertTrue(send_observation(self.endpoint, message))
                for _ in range(8):
                    ingress.poll(0.05)
                self.assertEqual(self.receiver.events, [message])
                now[0] += 10
                ingress.poll(0)
                self.assertEqual(stalled.recv(1), b"")
