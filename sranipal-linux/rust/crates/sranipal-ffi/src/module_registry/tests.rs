use super::*;
use sranipal_runtime::module_registry::INVALID_HANDLE;
use std::ptr;

struct Registry(u64);

impl Registry {
    fn new() -> Self {
        let mut handle = 0;
        assert_eq!(unsafe { srl_registry_create(&mut handle) }, 0);
        assert_ne!(handle, 0);
        Self(handle)
    }

    fn snapshot(&self) -> Vec<u8> {
        let mut len = usize::MAX;
        assert_eq!(
            unsafe { srl_registry_snapshot(self.0, ptr::null_mut(), 0, &mut len) },
            0
        );
        let mut output = vec![0xa5; len + 1];
        assert_eq!(
            unsafe { srl_registry_snapshot(self.0, output.as_mut_ptr(), output.len(), &mut len) },
            0
        );
        assert_eq!(output.pop(), Some(0xa5));
        assert_eq!(len, output.len());
        output
    }
}

impl Drop for Registry {
    fn drop(&mut self) {
        assert_eq!(srl_registry_close(self.0), 0);
    }
}

fn apply(handle: u64, op: u32, a: i32, b: i32, c: i32, pid: u32) -> SrlRegistryResult {
    let mut out = MaybeUninit::uninit();
    assert_eq!(
        unsafe { srl_registry_apply(handle, op, a, b, c, pid, out.as_mut_ptr()) },
        0
    );
    unsafe { out.assume_init() }
}

#[test]
fn sdk_and_abi_errors_are_distinct_and_never_mutate_the_registry() {
    let registry = Registry::new();
    assert_eq!(srl_registry_abi_version(), 2);
    assert_eq!(size_of::<SrlRegistryResult>(), 16);
    let h = registry.0;
    assert_eq!(
        apply(h, 3, 1, 0, 0, 0),
        SrlRegistryResult {
            status: -2,
            module: INVALID_HANDLE,
            revision: 0
        }
    );
    assert_eq!(
        unsafe { srl_registry_apply(h, 1, 0, 0, 0, 0, ptr::null_mut()) },
        1
    );
    let mut output = SrlRegistryResult {
        status: 7,
        module: 8,
        revision: 9,
    };
    assert_eq!(
        unsafe { srl_registry_apply(h, 0, 0, 0, 0, 0, &mut output) },
        1
    );
    assert_eq!(output.revision, 9);
    assert_eq!(registry.snapshot(), [0; 40]);
    assert_eq!(apply(h, 1, 0, 0, 0, 0).revision, 1);
    assert_eq!(
        apply(h, 4, 0, 99, 0, u32::MAX),
        SrlRegistryResult {
            status: 1011,
            module: INVALID_HANDLE,
            revision: 1
        }
    );
    assert_eq!(
        apply(h, 3, -7, 0, 0, 0),
        SrlRegistryResult {
            status: 0,
            module: 0,
            revision: 2
        }
    );
    assert_eq!(srl_registry_close(h), 0);
    assert_eq!(srl_registry_close(h), 0);
    assert_eq!(
        unsafe { srl_registry_apply(h, 2, 0, 0, 0, 0, &mut output) },
        5
    );
    assert_eq!(
        output,
        SrlRegistryResult {
            status: 7,
            module: 8,
            revision: 9
        }
    );
    let mut needed = usize::MAX;
    assert_eq!(
        unsafe { srl_registry_snapshot(h, ptr::null_mut(), 0, &mut needed) },
        5
    );
    assert_eq!(needed, usize::MAX);
    assert_ne!(Registry::new().0, h);
}

#[test]
fn short_invalid_and_aliasing_snapshot_buffers_preserve_caller_output() {
    let h = Registry::new();
    let mut output = [0x5au8; 39];
    let mut needed = 0;
    assert_eq!(
        unsafe { srl_registry_snapshot(h.0, output.as_mut_ptr(), output.len(), &mut needed) },
        2
    );
    assert_eq!(needed, 40);
    assert_eq!(output, [0x5a; 39]);
    needed = usize::MAX;
    let size_pointer: *mut usize = &mut needed;
    let out = output.as_mut_ptr();
    for (buffer, capacity, size) in [
        (ptr::null_mut(), 1, size_pointer),
        (out, output.len(), ptr::null_mut()),
        (size_pointer.cast(), size_of::<usize>(), size_pointer),
        (out, usize::MAX, size_pointer),
    ] {
        assert_eq!(
            unsafe { srl_registry_snapshot(h.0, buffer, capacity, size) },
            1
        );
    }
    assert_eq!(needed, usize::MAX);
    assert_eq!(output, [0x5a; 39]);
}

#[test]
fn snapshot_records_owners_link_and_destroyed_kind_without_padding() {
    let registry = Registry::new();
    let h = registry.0;
    apply(h, 1, 0, 0, 0, 0);
    for (id, kind) in [(0, 11), (1, 14), (2, -9)] {
        assert_eq!(apply(h, 3, kind, 0, 0, 0).module, id);
    }
    assert_eq!(apply(h, 4, 0, 11, 0, 0).status, 0);
    assert_eq!(apply(h, 4, 1, 11, 0, 0).status, 0);
    assert_eq!(apply(h, 4, 1, 12, 0, u32::MAX).status, 0);
    assert_eq!(apply(h, 4, 1, 12, 0, 3).status, 0);
    assert_eq!(apply(h, 5, 0, 1, 1, 0).status, 0);
    assert_eq!(apply(h, 4, 2, 15, 0, 0).revision, 10);
    let mut expected = Vec::new();
    expected.extend(10u64.to_le_bytes());
    expected.extend(9u64.to_le_bytes());
    expected.extend(0u64.to_le_bytes());
    // Active and counts. Two module records in handle order, two owners and
    // one link. Explicit byte order also checks signed kind representation.
    for n in [1u32, 2, 1, 3, 11, 0, 1, 0, 14, 1, 2, 2, 3, u32::MAX, 0, 1] {
        expected.extend(n.to_le_bytes());
    }
    for (kind, generation) in [(-9i32, 1u64), (11, 1), (14, 2)] {
        expected.extend(kind.to_le_bytes());
        expected.extend(generation.to_le_bytes());
    }
    assert_eq!(registry.snapshot(), expected);
    assert_eq!(apply(h, 2, 0, 0, 0, 0).revision, 11);
    let mut reset = vec![0u8; 40];
    reset[..8].copy_from_slice(&11u64.to_le_bytes());
    reset[8..16].copy_from_slice(&10u64.to_le_bytes());
    reset[16..24].copy_from_slice(&1u64.to_le_bytes());
    assert_eq!(registry.snapshot(), reset);
}

#[test]
fn concurrent_clients_share_one_identity_and_serialize_updates() {
    let registry = Registry::new();
    let h = registry.0;
    apply(h, 1, 0, 0, 0, 0);
    assert_eq!(apply(h, 3, 15, 0, 0, 0).module, 0);
    assert_eq!(apply(h, 4, 0, 11, 0, 0).status, 0);
    std::thread::scope(|scope| {
        for pid in 1..=8 {
            scope.spawn(move || {
                assert_eq!(apply(h, 3, 15, 0, 0, 0).module, 0);
                for _ in 0..8 {
                    assert_eq!(apply(h, 4, 0, 12, 0, pid).status, 0);
                }
            });
        }
    });
    let bytes = registry.snapshot();
    assert_eq!(u64::from_le_bytes(bytes[0..8].try_into().unwrap()), 11);
    assert_eq!(u64::from_le_bytes(bytes[8..16].try_into().unwrap()), 4);
    assert_eq!(u32::from_le_bytes(bytes[52..56].try_into().unwrap()), 8);
    let owners: Vec<_> = bytes[56..88]
        .as_chunks::<4>()
        .0
        .iter()
        .copied()
        .map(u32::from_le_bytes)
        .collect();
    assert_eq!(owners, (1..=8).collect::<Vec<_>>());
    assert_eq!(u64::from_le_bytes(bytes[92..100].try_into().unwrap()), 2);
}
