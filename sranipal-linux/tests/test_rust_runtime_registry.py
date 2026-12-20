"""Offline logical host lifecycle checks. Neither backend opens a device."""

from contextlib import contextmanager
import json
from pathlib import Path
import random
import unittest

from sranipal_linux.runtime_module_registry import create_runtime_registry
from sranipal_linux.runtime_protocol import ModuleCommand as Cmd
from sranipal_linux.rust_library import default_library


ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ('python', 'rust')
KINDS = (9, 10, 11, 12, 14, 15)
NO_ID = -(1 << 31)


@contextmanager
def registry_for(backend):
    registry = create_runtime_registry(backend=backend)
    try:
        yield registry
    finally:
        close = getattr(registry, 'close', None)
        if close is not None:
            close()


def snapshot(registry, handles):
    return (
        registry.context_active, registry.revision, registry.read_revision, dict(registry.modules),
        dict(registry.states), {h: set(owners) for h, owners in registry.owners.items()},
        set(registry.links), [registry.output_generation(k) for k in KINDS],
        [registry.kind_for_handle(h) for h in handles],
    )


@unittest.skipUnless(default_library().is_file(), 'Build the release Rust FFI library first')
class RustRuntimeRegistryTests(unittest.TestCase):
    def test_windows_lifecycle_transition_matrix(self):
        # API.dll state guards recorded in evidence/runtime-global-module-lifecycle.json.
        # A None means the API returns 1021 and leaves the original state intact.
        next_state = {
            Cmd.INITIALIZE: (1, 1, None, None, 1),
            Cmd.START:      (None, 2, 2, 2, None),
            Cmd.STOP:       (None, None, 3, 3, None),
            Cmd.RELEASE:    (None, None, None, 4, 4),
        }
        ordered = tuple(next_state)
        for backend in BACKENDS:
            with registry_for(backend) as reg:
                self.assertEqual(reg.create_context(), 0)
                for state in range(5):
                    for command in (*ordered, Cmd.DESTROY):
                        with self.subTest(backend=backend, state=state, command=command):
                            status, handle = reg.create(11)
                            self.assertEqual(status, 0)
                            for prepare in ordered[:state]:
                                self.assertEqual(reg.command(prepare, handle, 19), 0)
                            self.assertEqual(reg.states[handle], state)
                            prior = reg.output_generation(11)
                            got = reg.command(command, handle, 19)
                            if command == Cmd.DESTROY:
                                self.assertEqual(got, 0)
                                self.assertNotIn(handle, reg.states)
                                self.assertIsNone(reg.kind_for_handle(handle))
                                self.assertNotEqual(prior, reg.output_generation(11))
                                continue
                            target = next_state[command][state]
                            self.assertEqual(got, 1021 if target is None else 0)
                            final = state if target is None else target
                            self.assertEqual(reg.states[handle], final)
                            self.assertEqual(prior == reg.output_generation(11), state == final)
                            self.assertEqual(reg.command(Cmd.DESTROY, handle), 0)

    def test_successful_initial_call_orders_from_original_sdk(self):
        # This fixture records SDK calls against stubbed imports, including only the first
        # link argument. Resolve its symbolic handles via stored_handles. Supply the
        # destination and attach mode from the Linux pipeline under test.
        traces = json.loads((ROOT / 'tests/fixtures/sdk-status-lifetime-traces.json').read_text())
        selectors = {
            0: (11, 'eye_camera', 12, 'legacy_eye'),
            1: (9, 'face_camera', 10, 'legacy_lip'),
            2: (11, 'eye_camera', 14, 'modern_eye'),
            3: (9, 'face_camera', 15, 'modern_lip'),
        }
        records = {}
        for trace in traces['base_lifecycle_traces']:
            first = trace[0]
            if first['method'] == 'Initial' and first['result'] == 0:
                records.setdefault(first['selector'], first)
        self.assertEqual(records.keys(), selectors.keys())
        for selector, record in records.items():
            cam, cam_key, pred, pred_key = selectors[selector]
            for backend in BACKENDS:
                with self.subTest(selector=selector, backend=backend), registry_for(backend) as reg:
                    reg.create_context()
                    by_kind = {cam: cam_key, pred: pred_key}
                    handles = {}
                    for method, arg in record['calls']:
                        if method in ('ViveSR_GetContextInfo', 'ViveSR_GetParameterBool'):
                            continue
                        if method == 'ViveSR_CreateModule':
                            status, created = reg.create(arg)
                            self.assertEqual(status, 0)
                            handles[record['stored_handles'][by_kind[arg]]] = created
                        elif method == 'ViveSR_LinkModule':
                            destination = handles[record['stored_handles'][pred_key]]
                            self.assertEqual(reg.link(handles[arg], destination, 0), 0)
                        else:
                            command = {'ViveSR_InitialModule': Cmd.INITIALIZE,
                                       'ViveSR_StartModule': Cmd.START}[method]
                            self.assertEqual(reg.command(command, handles[arg], 901), 0)
                    self.assertEqual(reg.modules, {cam: 0, pred: 1})
                    self.assertEqual(reg.states, {0: 2, 1: 2})
                    self.assertEqual(reg.owners, {0: {901}, 1: {901}})
                    self.assertEqual(reg.links, {(0, 1)})

    def test_link_validation_priority_and_incident_cleanup(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), registry_for(backend) as reg:
                self.assertEqual(reg.link(20, 30, 2), -2)
                reg.create_context()
                for kind in KINDS:
                    self.assertEqual(reg.create(kind)[0], 0)
                camera, old, new = (reg.modules[k] for k in (11, 12, 14))
                self.assertEqual(reg.link(camera, 30, 2), 1011)
                self.assertEqual(reg.link(30, old, 2), 1011)
                self.assertEqual(reg.link(camera, old, 2), 1013)
                self.assertEqual(reg.link(camera, old, 0), 1014)
                reg.command(Cmd.INITIALIZE, camera)
                self.assertEqual(reg.link(camera, old, -1), 1014)
                for kind in KINDS:
                    reg.command(Cmd.INITIALIZE, reg.modules[kind])
                supported = ((11, 12), (11, 14), (9, 10), (9, 15))
                for src_kind, dst_kind in supported:
                    src, dst = reg.modules[src_kind], reg.modules[dst_kind]
                    prior = reg.revision
                    generation = reg.output_generation(src_kind)
                    for mode in (0, 1, 0):
                        self.assertEqual(reg.link(src, dst, mode), 0)
                    self.assertEqual(reg.revision, prior + 1)
                    self.assertEqual(reg.output_generation(src_kind), generation)
                    self.assertIn((src, dst), reg.links)
                self.assertEqual(reg.link(old, camera, 0), 1)  # supported Linux graphs
                self.assertEqual(reg.command(Cmd.START, camera), 0)
                self.assertEqual(reg.command(Cmd.STOP, camera), 0)
                self.assertEqual(reg.command(Cmd.RELEASE, camera), 0)
                self.assertIn((camera, old), reg.links)
                prior = reg.revision
                for _ in range(2):
                    self.assertEqual(reg.link(camera, old, -1), 0)
                self.assertEqual(reg.revision, prior + 1)
                self.assertEqual(reg.link(camera, old, 1), 0)
                reg.command(Cmd.DESTROY, old)
                self.assertNotIn((camera, old), reg.links)
                self.assertIn((camera, new), reg.links)
                reg.command(Cmd.DESTROY, camera)
                self.assertEqual(reg.links, {(reg.modules[9], reg.modules[k]) for k in (10, 15)})

    def test_global_identity_pid_ownership_and_output_lifetimes(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), registry_for(backend) as reg, registry_for(backend) as other:
                self.assertEqual(reg.create(11), (-2, NO_ID))
                self.assertEqual(reg.command(Cmd.START, 0), -2)
                reg.create_context()
                other.create_context()
                self.assertEqual(reg.create(11), (0, 0))
                self.assertEqual(reg.create(14), (0, 1))
                self.assertEqual(other.create(15), (0, 0))
                reg.command(Cmd.INITIALIZE, 0)
                reg.command(Cmd.START, 0, 51)
                running = reg.output_generation(11)
                revision = reg.revision
                for _ in range(2):
                    reg.create_context()
                    self.assertEqual(reg.create(11), (0, 0))
                    self.assertEqual(reg.command(Cmd.START, 0, 51), 0)
                    self.assertEqual(reg.command(Cmd.STOP, 0, 88), 0)
                self.assertEqual(reg.revision, revision)
                for cmd, pid, expected in ((Cmd.START, 0, {51}), (Cmd.START, 0xffffffff, {51, 0xffffffff}),
                                           (Cmd.STOP, 0, {51, 0xffffffff}), (Cmd.STOP, 51, {51, 0xffffffff}),
                                           (Cmd.RELEASE, 0, {51, 0xffffffff})):
                    self.assertEqual(reg.command(cmd, 0, pid), 0)
                    self.assertEqual(reg.owners[0], expected)
                    if cmd == Cmd.START:
                        self.assertEqual(reg.output_generation(11), running)
                self.assertEqual(reg.output_generation(14), (0, 0))
                self.assertEqual(reg.states[0], 4)
                for cmd in (Cmd.INITIALIZE, Cmd.START):
                    self.assertEqual(reg.command(cmd, 0), 0)
                running = reg.output_generation(11)
                self.assertEqual(reg.command(Cmd.STOP, 0, 51), 0)
                self.assertEqual(reg.states[0], 2)
                self.assertEqual(reg.output_generation(11), running)
                self.assertEqual(reg.command(Cmd.STOP, 0, 0xffffffff), 0)
                self.assertNotEqual(reg.output_generation(11), running)
                self.assertEqual(reg.owners[0], set())
                self.assertEqual(reg.command(Cmd.DESTROY, 0), 0)
                self.assertEqual(reg.command(Cmd.START, 0), 1011)
                self.assertEqual(reg.create(11), (0, 2))
                self.assertEqual(reg.kind_for_handle(2), 11)
                reg.destroy_context()
                self.assertEqual(reg.output_generation(11), (1, 0))
                self.assertEqual(reg.create_context(), 0)
                self.assertEqual(reg.create(11), (0, 0))
                self.assertEqual(reg.owners[0], set())
                self.assertEqual(other.modules, {15: 0})
                self.assertEqual(other.output_generation(15), (0, 0))
                reg.destroy_context()
                reg.destroy_context()
                self.assertEqual(reg.output_generation(14), (3, 0))

    def test_read_revision_survives_shared_owner_changes(self):
        # Explicit expected counters are independent of both implementations.
        # Each row gives the full revision and the revision guarding an output read.
        steps = [
            ('create_context', (), 1, 1),
            ('create', (11,), 2, 2),
            ('create', (14,), 3, 3),
            ('command', (Cmd.INITIALIZE, 0), 4, 4),
            ('command', (Cmd.INITIALIZE, 1), 5, 5),
            ('command', (Cmd.START, 0, 71), 6, 6),
            ('command', (Cmd.START, 0, 72), 7, 6),
            ('command', (Cmd.START, 0, 72), 7, 6),
            ('command', (Cmd.STOP, 0, 71), 8, 6),
            ('command', (Cmd.STOP, 0, 71), 8, 6),
            ('link', (0, 1, 0), 9, 7),
            ('link', (0, 1, 1), 9, 7),
            ('link', (0, 1, -1), 10, 8),
            ('command', (Cmd.STOP, 0, 72), 11, 9),
            ('command', (Cmd.RELEASE, 0), 12, 10),
            ('command', (Cmd.DESTROY, 0), 13, 11),
            ('destroy_context', (), 14, 12),
            ('create_context', (), 15, 13),
            ('create', (11,), 16, 14),
        ]
        for backend in BACKENDS:
            with registry_for(backend) as reg:
                self.assertEqual((reg.revision, reg.read_revision), (0, 0))
                for method, args, revision, read_revision in steps:
                    with self.subTest(backend=backend, method=method, args=args):
                        result = getattr(reg, method)(*args)
                        self.assertEqual(result[0] if method == 'create' else result, 0)
                        self.assertEqual((reg.revision, reg.read_revision), (revision, read_revision))

    def test_argument_precedence_and_nonwrapping_identifiers(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), registry_for(backend) as reg:
                self.assertEqual(reg.command(Cmd.START, 0, -1), -2)
                reg.create_context()
                self.assertEqual(reg.command(Cmd.START, 0, -1), 1011)
                reg.create(11)
                reg.create(14)
                reg.command(Cmd.INITIALIZE, 0)
                reg.command(Cmd.INITIALIZE, 1)
                before = snapshot(reg, [0, 1])
                for invalid_pid in (-1, 1 << 32, True):
                    with self.assertRaises(ValueError):
                        reg.command(Cmd.START, 0, invalid_pid)
                self.assertEqual(reg.command(Cmd.START, 1 << 32), 1011)
                self.assertEqual(reg.command((1 << 32) + Cmd.START, 0), 1)
                self.assertEqual(reg.link(1 << 32, 1, 0), 1011)
                self.assertEqual(reg.link(0, 1, 1 << 32), 1013)
                self.assertEqual(snapshot(reg, [0, 1]), before)

    def test_signed_wire_handle_exhaustion_and_reset(self):
        # Exercise the guard using only public calls. A destroyed slot stays retired
        # until global reset, including when very few modules are actually live.
        for backend in BACKENDS:
            with self.subTest(backend=backend), registry_for(backend) as reg:
                reg.create_context()
                self.assertEqual(reg.create(11), (0, 0))
                for expected in range(1, 32768):
                    self.assertEqual(reg.create(14), (0, expected))
                    self.assertEqual(reg.command(Cmd.DESTROY, expected), 0)
                revision = reg.revision
                self.assertEqual(reg.create(14), (1, NO_ID))
                self.assertEqual(reg.create(11), (0, 0))
                self.assertEqual(reg.revision, revision)
                self.assertIsNone(reg.kind_for_handle(32767))
                reg.destroy_context()
                reg.create_context()
                self.assertEqual(reg.create(14), (0, 0))

    def test_seeded_mixed_operations_match_after_every_step(self):
        rng = random.Random(0x5A11)
        pids = (0, 11, 12, 0xffffffff)
        # Mix generated requests with successful startups. This exercises owner
        # joins and live links between the deliberately unordered calls.
        startup = [
            ('destroy_context', ()), ('create_context', ()), ('create', (9,)), ('create', (15,)),
            ('command', (Cmd.INITIALIZE, 0)), ('command', (Cmd.INITIALIZE, 1)),
            ('command', (Cmd.START, 0, 11)), ('command', (Cmd.START, 1, 11)),
            ('link', (0, 1, 0)), ('command', (Cmd.START, 0, 12)),
            ('command', (Cmd.STOP, 0, 11)),
        ]
        lookups = {-1, 0, 32767}
        with registry_for('python') as ref, registry_for('rust') as native:
            for step in range(2048):
                pick = rng.randrange(100)
                phase = step % 128
                if phase < len(startup):
                    method, args = startup[phase]
                elif pick < 3:
                    method, args = 'destroy_context', ()
                elif pick < 11:
                    method, args = 'create_context', ()
                elif pick < 34:
                    method, args = 'create', (rng.choice(KINDS),)
                else:
                    handles = sorted(ref.states) + [-1]
                    if pick < 56:
                        method = 'link'
                        args = (rng.choice(handles), rng.choice(handles), rng.choice((-1, 0, 1, 2)))
                    else:
                        method = 'command'
                        args = (rng.choice((*Cmd, 99)), rng.choice(handles), rng.choice(pids))
                with self.subTest(step=step, operation=method, args=args):
                    self.assertEqual(getattr(native, method)(*args), getattr(ref, method)(*args))
                    lookups.update(ref.states)
                    self.assertEqual(snapshot(native, lookups), snapshot(ref, lookups))


if __name__ == '__main__':
    unittest.main()
