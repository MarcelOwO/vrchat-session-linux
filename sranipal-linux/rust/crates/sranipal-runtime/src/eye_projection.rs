//! Optional module predictions on an atomic eye frame. Keeping the values on
//! the same inode as the pixels also preserves coherence across split SDK reads.
use sranipal_core::eye_sdk;
use std::{fs::File, io, os::fd::AsRawFd};

const ATTRIBUTE: &std::ffi::CStr = c"user.sranipal.sdk-eye-predictions.v1";
const WORD_BYTES: usize = (6 + 30) * 4;

#[derive(Debug)]
pub(crate) struct Prediction {
    pub legacy: [f32; 6],
    pub modern: [f32; 30],
    pub modes: [Option<bool>; 2],
}

impl Prediction {
    pub(crate) fn write(&self, file: &File) -> io::Result<()> {
        let mut bytes = [0u8; WORD_BYTES + 2];
        for (dest, value) in bytes
            .as_chunks_mut::<4>()
            .0
            .iter_mut()
            .zip(self.legacy.iter().chain(&self.modern))
        {
            dest.copy_from_slice(&value.to_le_bytes());
        }
        for (byte, mode) in bytes[WORD_BYTES..].iter_mut().zip(self.modes) {
            *byte = match mode {
                None => 0,
                Some(false) => 1,
                Some(true) => 2,
            };
        }
        if unsafe {
            libc::fsetxattr(
                file.as_raw_fd(),
                ATTRIBUTE.as_ptr(),
                bytes.as_ptr().cast(),
                bytes.len(),
                0,
            )
        } < 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    pub(crate) fn apply(file: &File, body: &mut [u8]) -> io::Result<[Option<bool>; 2]> {
        let mut bytes = [0u8; WORD_BYTES + 2];
        let n = unsafe {
            libc::fgetxattr(
                file.as_raw_fd(),
                ATTRIBUTE.as_ptr(),
                bytes.as_mut_ptr().cast(),
                bytes.len(),
            )
        };
        if n < 0 {
            let error = io::Error::last_os_error();
            return if matches!(error.raw_os_error(), Some(libc::ENODATA | libc::EOPNOTSUPP)) {
                Ok([None; 2])
            } else {
                Err(error)
            };
        }
        if n as usize != bytes.len() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "wrong SDK eye prediction length",
            ));
        }
        let mut modes = [None; 2];
        for (mode, tag) in modes.iter_mut().zip(&bytes[WORD_BYTES..]) {
            *mode = match tag {
                0 => None,
                1 => Some(false),
                2 => Some(true),
                _ => {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "invalid SDK eye predictor mode",
                    ))
                }
            };
        }
        let (words, _) = bytes[..WORD_BYTES].as_chunks::<4>();
        let values: [f32; 36] = std::array::from_fn(|i| f32::from_le_bytes(words[i]));
        if values.iter().any(|v| !v.is_finite()) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "nonfinite SDK eye prediction",
            ));
        }
        if !matches!(
            body.len(),
            eye_sdk::FRAME_BYTES | crate::eye_processing::IMAGE_PAYLOAD_BYTES
        ) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "wrong SDK eye frame layout",
            ));
        }
        let (sdk, aux) = body.split_at_mut(eye_sdk::FRAME_BYTES);
        let projected = eye_sdk::replace_expressions(
            sdk.as_ref().try_into().unwrap(),
            values[6..].try_into().unwrap(),
        )
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
        sdk.copy_from_slice(&projected);
        if !aux.is_empty() {
            let start = sranipal_core::gaze::VERBOSE_BYTES;
            let end = start + 6 * 4;
            aux[start..end].copy_from_slice(&bytes[..6 * 4]);
            aux[end + crate::eye_processing::IMAGE_BYTES..]
                .copy_from_slice(&bytes[6 * 4..WORD_BYTES]);
        }
        Ok(modes)
    }
}
