import unittest

from sranipal_linux.runtime_module_registry import RuntimeModuleRegistry
from sranipal_linux.runtime_protocol import ModuleCommand as Command


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = RuntimeModuleRegistry()

    def create_initialized(self, kind=11):
        self.assertEqual(self.registry.create_context(), 0)
        status, handle = self.registry.create(kind)
        self.assertEqual(status, 0)
        self.assertEqual(self.registry.command(Command.INITIALIZE, handle), 0)
        return handle

    def test_global_context_is_required_and_handles_are_reused_by_type(self):
        registry = self.registry
        self.assertEqual(registry.create(11), (-2, -(1 << 31)))
        self.assertEqual(registry.command(Command.START, 0, 10), -2)
        registry.create_context()
        self.assertEqual(registry.create(11), (0, 0))
        self.assertEqual(registry.create(14), (0, 1))
        self.assertEqual(registry.create(11), (0, 0))
        registry.create_context()
        self.assertEqual(registry.states, {0: 0, 1: 0})
        self.assertEqual(registry.owners, {0: set(), 1: set()})
        self.assertEqual(registry.kind_for_handle(1), 14)
        self.assertIsNone(registry.kind_for_handle(2))
        self.assertEqual(registry.command(Command.START, 2, 10), 1011)

    def test_same_pid_starts_are_boolean_ownership(self):
        handle = self.create_initialized()
        registry = self.registry
        for _ in range(3):
            self.assertEqual(registry.command(Command.START, handle, 55), 0)
        self.assertEqual(registry.owners[handle], {55})
        self.assertEqual(registry.command(Command.STOP, handle, 55), 0)
        self.assertEqual(registry.states[handle], 3)
        self.assertEqual(registry.owners[handle], set())
        self.assertEqual(registry.create(11), (0, handle))
        self.assertEqual(registry.command(Command.START, handle, 55), 0)
        self.assertEqual(registry.states[handle], 2)

    def test_other_process_keeps_module_running_and_unknown_owner_is_noop(self):
        handle = self.create_initialized()
        registry = self.registry
        for pid in (55, 66):
            self.assertEqual(registry.command(Command.START, handle, pid), 0)
        self.assertEqual(registry.command(Command.STOP, handle, 77), 0)
        self.assertEqual((registry.states[handle], registry.owners[handle]), (2, {55, 66}))
        self.assertEqual(registry.command(Command.STOP, handle, 55), 0)
        self.assertEqual((registry.states[handle], registry.owners[handle]), (2, {66}))
        self.assertEqual(registry.command(Command.STOP, handle, 66), 0)
        self.assertEqual((registry.states[handle], registry.owners[handle]), (3, set()))

    def test_pid_zero_force_stop_and_release_keep_owner_tree(self):
        handle = self.create_initialized()
        registry = self.registry
        registry.command(Command.START, handle, 55)
        registry.command(Command.START, handle, 66)
        self.assertEqual(registry.command(Command.STOP, handle, 0), 0)
        self.assertEqual((registry.states[handle], registry.owners[handle]), (3, {55, 66}))
        # A repeated Stop in state 3 returns before inspecting its PID.
        self.assertEqual(registry.command(Command.STOP, handle, 55), 0)
        self.assertEqual(registry.owners[handle], {55, 66})
        self.assertEqual(registry.command(Command.RELEASE, handle), 0)
        self.assertEqual((registry.states[handle], registry.owners[handle]), (4, {55, 66}))
        self.assertEqual(registry.command(Command.INITIALIZE, handle), 0)
        self.assertEqual(registry.command(Command.START, handle, 0), 0)
        self.assertEqual(registry.owners[handle], {55, 66})
        registry.command(Command.STOP, handle, 55)
        self.assertEqual((registry.states[handle], registry.owners[handle]), (2, {66}))

    def test_exact_lifecycle_state_guards(self):
        allowed = {
            Command.INITIALIZE: {0: 1, 1: 1, 4: 1},
            Command.START: {1: 2, 2: 2, 3: 2},
            Command.STOP: {2: 3, 3: 3},
            Command.RELEASE: {3: 4, 4: 4},
        }
        for command, transitions in allowed.items():
            for state in range(5):
                with self.subTest(command=command, state=state):
                    registry = RuntimeModuleRegistry()
                    registry.create_context()
                    _, handle = registry.create(11)
                    registry.states[handle] = state
                    result = registry.command(command, handle, 12)
                    self.assertEqual(result, 0 if state in transitions else 1021)
                    self.assertEqual(registry.states[handle], transitions.get(state, state))
                    self.assertEqual(registry.owners[handle],
                                     {12} if command == Command.START and state in transitions else set())

    def test_destroy_removes_running_module_owners_and_incident_links(self):
        registry = self.registry
        camera = self.create_initialized()
        _, prediction = registry.create(14)
        _, face = registry.create(9)
        _, lip = registry.create(15)
        links = registry.links
        links.update(((camera, prediction), (face, lip)))
        registry.command(Command.START, camera, 55)
        registry.command(Command.START, camera, 66)
        self.assertEqual(registry.command(Command.DESTROY, camera, 77), 0)
        self.assertIs(registry.links, links)
        self.assertEqual(links, {(face, lip)})
        self.assertNotIn(camera, registry.states)
        self.assertNotIn(camera, registry.owners)
        self.assertNotIn(11, registry.modules)
        self.assertEqual(registry.command(Command.STOP, camera, 55), 1011)
        status, replacement = registry.create(11)
        self.assertEqual(status, 0)
        self.assertGreater(replacement, lip)

    def test_stop_and_release_preserve_links_and_stopped_module_identity(self):
        registry = self.registry
        camera = self.create_initialized()
        _, prediction = registry.create(14)
        registry.links.add((camera, prediction))
        for command in (Command.START, Command.STOP, Command.RELEASE):
            self.assertEqual(registry.command(command, camera, 55), 0)
        self.assertEqual(registry.links, {(camera, prediction)})
        self.assertEqual(registry.create(11), (0, camera))
        self.assertEqual(registry.states[camera], 4)

    def test_global_reset_preserves_map_identity_and_monotonic_revision(self):
        registry = self.registry
        maps = registry.modules, registry.states, registry.owners, registry.links
        camera = self.create_initialized()
        registry.command(Command.START, camera, 55)
        registry.links.add((0, 1))
        revision = registry.revision
        self.assertEqual(registry.destroy_context(), 0)
        self.assertFalse(registry.context_active)
        for before, after in zip(maps, (registry.modules, registry.states, registry.owners, registry.links)):
            self.assertIs(before, after)
            self.assertFalse(after)
        self.assertGreater(registry.revision, revision)
        registry.create_context()
        self.assertEqual(registry.create(11), (0, 0))
        self.assertGreater(registry.revision, revision)

    def test_revision_marks_transitions_but_not_rejected_or_idempotent_commands(self):
        registry = self.registry
        handle = self.create_initialized()
        registry.command(Command.START, handle, 55)
        revision = registry.revision
        self.assertEqual(registry.command(Command.START, handle, 55), 0)
        self.assertEqual(registry.command(Command.RELEASE, handle), 1021)
        self.assertEqual(registry.command(Command.STOP, 123, 55), 1011)
        self.assertEqual(registry.revision, revision)
        registry.command(Command.STOP, handle, 55)
        self.assertGreater(registry.revision, revision)
        revision = registry.revision
        registry.command(Command.STOP, handle, 55)
        self.assertEqual(registry.revision, revision)

    def test_handle_exhaustion_never_wraps(self):
        registry = self.registry
        registry.create_context()
        registry._next_id = 32767
        self.assertEqual(registry.create(11), (0, 32767))
        self.assertEqual(registry.create(14), (1, -(1 << 31)))
        self.assertEqual(registry.create(11), (0, 32767))
        self.assertEqual(registry.states, {32767: 0})

    def test_output_generation_ignores_owners_and_unrelated_modules(self):
        registry = self.registry
        camera = self.create_initialized()
        registry.command(Command.START, camera, 55)
        generation = registry.output_generation(11)
        revision = registry.revision
        registry.command(Command.START, camera, 66)
        registry.command(Command.STOP, camera, 66)
        self.assertEqual(registry.output_generation(11), generation)
        self.assertGreater(registry.revision, revision)
        _, other = registry.create(9)
        for command in (Command.INITIALIZE, Command.START, Command.STOP,
                        Command.RELEASE, Command.DESTROY):
            self.assertEqual(registry.command(command, other, 66), 0)
            self.assertEqual(registry.output_generation(11), generation)
        registry.command(Command.STOP, camera, 55)
        self.assertNotEqual(registry.output_generation(11), generation)

    def test_output_generation_survives_destroy_and_global_id_reuse(self):
        registry = self.registry
        camera = self.create_initialized()
        registry.command(Command.START, camera, 55)
        first = registry.output_generation(11)
        registry.command(Command.DESTROY, camera)
        self.assertNotEqual(registry.output_generation(11), first)
        camera = self.create_initialized()
        registry.command(Command.START, camera, 55)
        second = registry.output_generation(11)
        registry.destroy_context()
        camera = self.create_initialized()
        self.assertEqual(camera, 0)
        registry.command(Command.START, camera, 55)
        self.assertNotIn(registry.output_generation(11), (first, second))


if __name__ == '__main__':
    unittest.main()
