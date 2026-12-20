//! Recorded eye events accepted by the Python readout: timed-eye v1/v2/v3,
//! inner service messages, and the three explicit USB envelope profiles.
use crate::{eye_events::Association, Error, Result};
use sranipal_core::wire::{Framer, Message, Mode, Packet, MAX_MESSAGE};
use std::{
    collections::VecDeque,
    fs,
    io::{self, BufRead, BufReader, Read},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
};

const ASSOCIATIONS: [Association; 4] = [
    Association::HtcBuffer,
    Association::LatestImage,
    Association::MatchingFrameId,
    Association::WearableOnly,
];
const NAMES: [&str; 4] = [
    "htc-buffer",
    "latest-image",
    "matching-frame-id",
    "wearable-only",
];

impl Association {
    pub fn parse(s: &str) -> Result<Self> {
        NAMES
            .iter()
            .position(|&n| s == n)
            .map(|i| ASSOCIATIONS[i])
            .ok_or(Error::Invalid("unknown eye association"))
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::HtcBuffer => NAMES[0],
            Self::LatestImage => NAMES[1],
            Self::MatchingFrameId => NAMES[2],
            Self::WearableOnly => NAMES[3],
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub enum Format {
    Timed,
    Raw { mode: Mode, offset_us: i64 },
}

pub struct Record {
    pub message: Message,
    pub offset_us: i64,
}

struct Raw {
    framer: Framer,
    queue: VecDeque<Packet>,
    offset_us: i64,
}

pub struct EyeReplay<R> {
    reader: BufReader<R>,
    raw: Option<Raw>,
    pub association: Association,
    pub allow_partial: bool,
}

fn read_byte(reader: &mut impl Read) -> Result<u8> {
    let mut buf = [0; 1];
    reader.read_exact(&mut buf)?;
    Ok(buf[0])
}

impl<R: Read> EyeReplay<R> {
    pub fn new(
        input: R,
        format: Format,
        association: Option<Association>,
        allow_partial: bool,
    ) -> Result<Self> {
        let mut reader = BufReader::new(input);
        let mut selected = association.unwrap_or(Association::HtcBuffer);
        let mut partial = allow_partial;
        let raw = match format {
            Format::Timed => {
                let mut magic = [0; 8];
                reader.read_exact(&mut magic)?;
                match &magic {
                    b"SREYET01" => {}
                    b"SREYET02" | b"SREYET03" => {
                        let recorded = *ASSOCIATIONS
                            .get(usize::from(read_byte(&mut reader)?))
                            .ok_or(Error::Invalid("invalid timed eye capture association"))?;
                        if association.is_some_and(|value| value != recorded) {
                            return Err(Error::Invalid(
                                "association conflicts with timed eye capture",
                            ));
                        }
                        selected = recorded;
                        if &magic == b"SREYET03" {
                            match read_byte(&mut reader)? {
                                0 => {}
                                1 => partial = true,
                                _ => {
                                    return Err(Error::Invalid(
                                        "invalid timed eye measurement flags",
                                    ))
                                }
                            }
                        }
                    }
                    _ => return Err(Error::Invalid("invalid timed eye capture header")),
                }
                None
            }
            Format::Raw { mode, offset_us } => Some(Raw {
                framer: Framer::new(mode).map_err(|_| Error::Invalid("invalid USB channel"))?,
                queue: VecDeque::new(),
                offset_us,
            }),
        };
        Ok(Self {
            reader,
            raw,
            association: selected,
            allow_partial: partial,
        })
    }

    pub fn next_record(&mut self) -> Result<Option<Record>> {
        if let Some(raw) = &mut self.raw {
            loop {
                if let Some(packet) = raw.queue.pop_front() {
                    return Ok(Some(Record {
                        message: packet.message,
                        offset_us: raw.offset_us,
                    }));
                }
                let bytes = self.reader.fill_buf()?;
                if bytes.is_empty() {
                    raw.framer
                        .finish()
                        .map_err(|_| Error::Invalid("truncated service or USB capture"))?;
                    return Ok(None);
                }
                let n = bytes.len();
                raw.queue = raw
                    .framer
                    .feed(bytes)
                    .map_err(|_| Error::Invalid("invalid service or USB framing"))?
                    .into();
                self.reader.consume(n);
            }
        }
        if self.reader.fill_buf()?.is_empty() {
            return Ok(None);
        }
        let mut header = [0; 12];
        self.reader.read_exact(&mut header)?;
        let size = u32::from_le_bytes(header[..4].try_into().unwrap()) as usize;
        if !(24..=MAX_MESSAGE).contains(&size) {
            return Err(Error::Invalid("invalid timed eye record size"));
        }
        let offset_us = i64::from_le_bytes(header[4..].try_into().unwrap());
        let mut body = vec![0; size];
        self.reader.read_exact(&mut body)?;
        let message = Message::decode(&body)
            .map_err(|_| Error::Invalid("invalid service message in timed eye capture"))?;
        let [kind, _, _, opcode, status] = message.words;
        if kind != 0x53 || status != 0 || !matches!(opcode, 0x505 | 0x508 | 0x509 | 0x50b) {
            return Err(Error::Invalid("unexpected message in timed eye capture"));
        }
        Ok(Some(Record { message, offset_us }))
    }
}

impl EyeReplay<fs::File> {
    /// Opening the frame lease clears a prior eye.frame. A caller who chose
    /// that same inode as replay input must keep the original capture.
    pub fn check_output(&self, directory: &Path) -> Result<()> {
        match fs::symlink_metadata(directory.join("eye.frame")) {
            Ok(target) => {
                let source = self.reader.get_ref().metadata()?;
                if target.dev() == source.dev() && target.ino() == source.ino() {
                    return Err(Error::Invalid("eye replay input is also the output frame"));
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
        Ok(())
    }

    pub fn open(
        path: &Path,
        format: Format,
        association: Option<Association>,
        allow_partial: bool,
    ) -> Result<Self> {
        if !fs::metadata(path)?.is_file() {
            return Err(Error::Invalid("eye replay input must be a regular file"));
        }
        let input = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY)
            .open(path)?;
        if !input.metadata()?.is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "eye replay input must be a regular file",
            )
            .into());
        }
        Self::new(input, format, association, allow_partial)
    }
}

#[cfg(test)]
mod tests;
