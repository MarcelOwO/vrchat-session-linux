//! Owned global ViveSR module registries. No hardware or transport calls.
use crate::model::boundary;
use sranipal_runtime::module_registry::{ModuleRegistry, Operation};
use std::{
    collections::HashMap,
    mem::{size_of, MaybeUninit},
    slice,
    sync::{Mutex, OnceLock},
};

#[derive(Default)]
struct Handles {
    last: u64,
    open: HashMap<u64, ModuleRegistry>,
}

fn handles() -> &'static Mutex<Handles> {
    static HANDLES: OnceLock<Mutex<Handles>> = OnceLock::new();
    HANDLES.get_or_init(Default::default)
}

#[derive(Debug, PartialEq, Eq)]
#[repr(C)]
pub struct SrlRegistryResult {
    status: i32,
    module: i32,
    revision: u64,
}

#[no_mangle]
pub extern "C" fn srl_registry_abi_version() -> u32 {
    2
}

/// # Safety
/// The caller supplies one aligned, writable u64 for the duration of this call.
#[no_mangle]
pub unsafe extern "C" fn srl_registry_create(out: *mut u64) -> i32 {
    boundary(|| {
        if out.is_null() || !out.is_aligned() {
            return Err(1);
        }
        let mut table = handles().lock().map_err(|_| 3)?;
        let token = table.last.checked_add(1).ok_or(4)?;
        table.open.try_reserve(1).map_err(|_| 4)?;
        table.open.insert(token, ModuleRegistry::default());
        table.last = token;
        out.write(token);
        Ok(())
    })
}

#[no_mangle]
pub extern "C" fn srl_registry_close(handle: u64) -> i32 {
    boundary(|| {
        handles().lock().map_err(|_| 3)?.open.remove(&handle);
        Ok(())
    })
}

/// # Safety
/// The caller supplies one aligned, writable result for the duration of this call.
#[no_mangle]
pub unsafe extern "C" fn srl_registry_apply(
    handle: u64,
    op: u32,
    a: i32,
    b: i32,
    c: i32,
    pid: u32,
    out: *mut SrlRegistryResult,
) -> i32 {
    boundary(|| {
        if out.is_null() || !out.is_aligned() {
            return Err(1);
        }
        let op = match op {
            1 => Operation::CreateContext,
            2 => Operation::DestroyContext,
            3 => Operation::Create(a),
            4 => Operation::Command {
                handle: a,
                command: b,
                pid,
            },
            5 => Operation::Link {
                source: a,
                destination: b,
                mode: c,
            },
            _ => return Err(1),
        };
        let mut table = handles().lock().map_err(|_| 3)?;
        let registry = table.open.get_mut(&handle).ok_or(5)?;
        let (status, module) = registry.apply(op);
        out.write(SrlRegistryResult {
            status,
            module,
            revision: registry.revision(),
        });
        Ok(())
    })
}

// Header and records are fixed-width little endian, including on 32-bit hosts.
// A registry can have at most 32768 modules and one generation entry per
// allocated handle. Nonzero u32 PID keys bound each module's owner count.
fn snapshot_len(registry: &ModuleRegistry) -> Option<usize> {
    let base = 40usize
        .checked_add(registry.links().len().checked_mul(8)?)?
        .checked_add(registry.output_generations().len().checked_mul(12)?)?;
    registry.modules().values().try_fold(base, |len, module| {
        len.checked_add(16)?
            .checked_add(module.owners.len().checked_mul(4)?)
    })
}

fn encode(registry: &ModuleRegistry, mut output: &mut [MaybeUninit<u8>]) {
    let mut put = |value: &[u8]| {
        let (field, rest) = std::mem::take(&mut output).split_at_mut(value.len());
        for (dst, &byte) in field.iter_mut().zip(value) {
            dst.write(byte);
        }
        output = rest;
    };
    put(&registry.revision().to_le_bytes());
    put(&registry.read_revision().to_le_bytes());
    put(&registry.output_epoch().to_le_bytes());
    put(&u32::from(registry.active()).to_le_bytes());
    put(&(registry.modules().len() as u32).to_le_bytes());
    put(&(registry.links().len() as u32).to_le_bytes());
    put(&(registry.output_generations().len() as u32).to_le_bytes());
    for (&handle, module) in registry.modules() {
        put(&module.kind.to_le_bytes());
        put(&handle.to_le_bytes());
        put(&(module.state as u32).to_le_bytes());
        put(&(module.owners.len() as u32).to_le_bytes());
        for pid in &module.owners {
            put(&pid.to_le_bytes());
        }
    }
    for (source, destination) in registry.links() {
        put(&source.to_le_bytes());
        put(&destination.to_le_bytes());
    }
    for (kind, generation) in registry.output_generations() {
        put(&kind.to_le_bytes());
        put(&generation.to_le_bytes());
    }
}

/// # Safety
/// `needed` must point to one aligned writable usize. Unless null, `out`
/// must cover `capacity` writable bytes. The two regions must be disjoint
/// and exclusively writable for this call. No caller-owned pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_registry_snapshot(
    handle: u64,
    out: *mut u8,
    capacity: usize,
    needed: *mut usize,
) -> i32 {
    boundary(|| {
        if needed.is_null()
            || !needed.is_aligned()
            || (out.is_null() && capacity != 0)
            || capacity > isize::MAX as usize
        {
            return Err(1);
        }
        let out_end = (out as usize).checked_add(capacity).ok_or(1)?;
        let size_end = (needed as usize).checked_add(size_of::<usize>()).ok_or(1)?;
        if capacity != 0 && (out as usize) < size_end && (needed as usize) < out_end {
            return Err(1);
        }
        let table = handles().lock().map_err(|_| 3)?;
        let registry = table.open.get(&handle).ok_or(5)?;
        let len = snapshot_len(registry)
            .filter(|&n| n <= isize::MAX as usize)
            .ok_or(4)?;
        needed.write(len);
        if out.is_null() {
            return Ok(());
        }
        if capacity < len {
            return Err(2);
        }
        encode(
            registry,
            slice::from_raw_parts_mut(out.cast::<MaybeUninit<u8>>(), len),
        );
        Ok(())
    })
}

#[cfg(test)]
mod tests;
