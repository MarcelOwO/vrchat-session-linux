use super::*;
use Operation::*;

fn command(registry: &mut ModuleRegistry, handle: i32, command: i32, pid: u32) -> i32 {
    let (status, returned) = registry.apply(Command {
        handle,
        command,
        pid,
    });
    assert_eq!(returned, INVALID_HANDLE);
    status
}

fn create(registry: &mut ModuleRegistry, kind: i32) -> i32 {
    let (status, handle) = registry.apply(Create(kind));
    assert_eq!(status, 0);
    handle
}

fn initialized_registry() -> ModuleRegistry {
    let mut registry = ModuleRegistry::default();
    assert_eq!(registry.apply(CreateContext), (0, INVALID_HANDLE));
    registry
}

#[test]
fn context_precedence_and_epoch_on_reused_handles() {
    let mut registry = ModuleRegistry::default();
    assert_eq!(registry.apply(Create(12)), (-2, INVALID_HANDLE));
    assert_eq!(command(&mut registry, -1, 99, 0), -2);
    assert_eq!(
        registry
            .apply(Link {
                source: 0,
                destination: 1,
                mode: 99
            })
            .0,
        -2
    );
    assert_eq!(registry.revision(), 0);
    registry.apply(DestroyContext);
    assert_eq!(registry.output_generation(12), (1, 0));
    registry.apply(CreateContext);
    registry.apply(CreateContext);
    assert_eq!(registry.revision(), 2);
    assert_eq!(command(&mut registry, -1, 99, u32::MAX), 1011);
    let eye = create(&mut registry, 12);
    assert_eq!(command(&mut registry, eye, 99, 0), 1);
    assert_eq!(command(&mut registry, eye, 11, 0), 0);
    assert_eq!(command(&mut registry, eye, 15, 0), 0);
    assert_eq!(registry.output_generation(12), (1, 2));
    assert!(registry.handle(12).is_none());
    let next = create(&mut registry, 12);
    assert_eq!(next, eye + 1);
    assert_eq!(command(&mut registry, eye, 11, 0), 1011);
    registry.apply(DestroyContext);
    assert!(!registry.active());
    assert!(registry.modules().is_empty());
    assert_eq!(registry.output_generation(12), (2, 0));
    registry.apply(CreateContext);
    assert_eq!(create(&mut registry, 12), eye);
    assert_eq!(registry.revision(), 9);
    assert_eq!(registry.read_revision(), 9);
}

#[test]
fn every_lifecycle_transition_matches_its_sdk_status_and_invalidation() {
    // Rows are the current state; columns are commands 11..15. -1 denotes
    // rejection with SDK status 1021. Column 15 always destroys the module.
    let matrix = [
        ([1, -1, -1, -1], &[][..]),
        ([1, 2, -1, -1], &[11][..]),
        ([-1, 2, 3, -1], &[11, 12][..]),
        ([-1, 2, 3, 4], &[11, 12, 13][..]),
        ([1, -1, -1, 4], &[11, 12, 13, 14][..]),
    ];
    for (old, (expected, path)) in matrix.into_iter().enumerate() {
        for cmd in 11..=15 {
            let mut registry = initialized_registry();
            let id = create(&mut registry, 9);
            for &step in path {
                assert_eq!(command(&mut registry, id, step, 0), 0);
            }
            let revision = registry.revision();
            let generation = registry.output_generation(9).1;
            let status = command(&mut registry, id, cmd, 0);
            let changed = if cmd == 15 {
                assert_eq!(status, 0);
                assert!(!registry.modules().contains_key(&id));
                true
            } else {
                let next = expected[(cmd - 11) as usize];
                assert_eq!(status, if next < 0 { 1021 } else { 0 });
                let actual = registry.modules()[&id].state as i32;
                assert_eq!(actual, if next < 0 { old as i32 } else { next });
                actual != old as i32
            };
            assert_eq!(registry.revision(), revision + u64::from(changed));
            assert_eq!(registry.read_revision(), registry.revision());
            assert_eq!(
                registry.output_generation(9),
                (0, generation + u64::from(changed))
            );
        }
    }
}

#[test]
fn ownership_is_shared_across_clients_and_zero_stop_preserves_other_pids() {
    let mut registry = initialized_registry();
    let eye = create(&mut registry, 12);
    let facial = create(&mut registry, 10);
    assert_eq!(command(&mut registry, eye, 11, 5), 0);
    assert_eq!(command(&mut registry, eye, 12, 5), 0);
    let rev = registry.revision();
    for pid in [5, 0, u32::MAX, u32::MAX] {
        assert_eq!(command(&mut registry, eye, 12, pid), 0);
    }
    assert_eq!(registry.revision(), rev + 1);
    assert_eq!(registry.read_revision(), rev);
    assert_eq!(registry.output_generation(12), (0, 2));
    assert_eq!(command(&mut registry, eye, 13, 77), 0);
    assert_eq!(registry.revision(), rev + 1);
    assert_eq!(registry.read_revision(), rev);
    assert_eq!(command(&mut registry, eye, 13, 5), 0);
    assert_eq!(registry.modules()[&eye].state, ModuleState::Running);
    assert_eq!(registry.modules()[&eye].owners, BTreeSet::from([u32::MAX]));
    assert_eq!(registry.revision(), rev + 2);
    assert_eq!(registry.read_revision(), rev);
    assert_eq!(registry.output_generation(12), (0, 2));
    assert_eq!(command(&mut registry, eye, 13, 0), 0);
    assert_eq!(command(&mut registry, eye, 13, u32::MAX), 0);
    assert_eq!(registry.revision(), rev + 3);
    assert_eq!(registry.read_revision(), rev + 1);
    assert_eq!(registry.modules()[&eye].state, ModuleState::Stopped);
    assert_eq!(registry.modules()[&eye].owners, BTreeSet::from([u32::MAX]));
    assert_eq!(command(&mut registry, eye, 12, 0), 0);
    assert_eq!(command(&mut registry, eye, 13, u32::MAX), 0);
    assert!(registry.modules()[&eye].owners.is_empty());
    assert_eq!(registry.modules()[&eye].state, ModuleState::Stopped);
    assert_eq!(registry.output_generation(12), (0, 5));
    assert_eq!(registry.read_revision(), rev + 3);
    assert_eq!(registry.output_generation(10), (0, 0));
    assert!(registry.modules()[&facial].owners.is_empty());
}

#[test]
fn link_error_order_and_destroying_only_incident_links() {
    let mut registry = initialized_registry();
    for kind in [11, 12, 14, 9, 10, 15] {
        create(&mut registry, kind);
    }
    let link = |r: &mut ModuleRegistry, source, destination, mode| {
        r.apply(Link {
            source,
            destination,
            mode,
        })
        .0
    };
    assert_eq!(link(&mut registry, 99, 1, 88), 1011);
    assert_eq!(link(&mut registry, 0, 3, 88), 1013);
    assert_eq!(link(&mut registry, 0, 3, 0), 1014);
    assert_eq!(link(&mut registry, 0, 1, -1), 1014);
    for id in 0..6 {
        assert_eq!(command(&mut registry, id, 11, 0), 0);
    }
    assert_eq!(link(&mut registry, 0, 3, 0), 1);
    assert_eq!(link(&mut registry, 1, 0, 0), 1);
    let revision = registry.revision();
    for (source, destination) in [(0, 1), (0, 2), (3, 4), (3, 5)] {
        assert_eq!(link(&mut registry, source, destination, 0), 0);
        assert_eq!(link(&mut registry, source, destination, 1), 0);
    }
    assert_eq!(registry.revision(), revision + 4);
    assert_eq!(link(&mut registry, 0, 2, -1), 0);
    assert_eq!(link(&mut registry, 0, 2, -1), 0);
    assert_eq!(registry.revision(), revision + 5);
    assert_eq!(command(&mut registry, 1, 15, 0), 0);
    assert_eq!(registry.links(), &BTreeSet::from([(3, 4), (3, 5)]));
    assert_eq!(registry.output_generation(12), (0, 2));
    assert_eq!(registry.output_generation(11), (0, 1));
    assert_eq!(command(&mut registry, 3, 15, 0), 0);
    assert!(registry.links().is_empty());
    assert_eq!(registry.revision(), revision + 7);
    assert_eq!(registry.read_revision(), revision + 7);
}

#[test]
fn signed_wire_handle_space_never_reuses_a_destroyed_id_until_global_reset() {
    let mut registry = initialized_registry();
    let persistent = create(&mut registry, i32::MIN);
    for expected in 1..=i32::from(i16::MAX) {
        assert_eq!(create(&mut registry, i32::MAX), expected);
        assert_eq!(command(&mut registry, expected, 15, u32::MAX), 0);
    }
    let revision = registry.revision();
    assert_eq!(registry.apply(Create(i32::MAX)), (1, INVALID_HANDLE));
    assert_eq!(create(&mut registry, i32::MIN), persistent);
    assert_eq!(registry.revision(), revision);
    assert_eq!(registry.output_generation(i32::MAX), (0, 32767));
    registry.apply(DestroyContext);
    registry.apply(CreateContext);
    assert_eq!(create(&mut registry, i32::MAX), 0);
    assert_eq!(registry.output_generation(i32::MAX), (1, 0));
}
