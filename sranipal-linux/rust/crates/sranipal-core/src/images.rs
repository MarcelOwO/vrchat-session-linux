//! Owned limited-eye images and source sequence pairing, without clocks or I/O.
//! Arrival expiry is an optional Linux policy, not a claimed Windows timeout.
pub const PIXELS: usize = 10_000;

#[derive(Clone, Debug, PartialEq)]
pub struct Image {
    pub eye: u32,
    pub frame: u32,
    pub timestamp: u64,
    pub pixels: Vec<u8>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Pending {
    pub image: Image,
    pub arrival: Option<f64>,
}

#[derive(Debug, PartialEq)]
pub struct Pair(pub [Pending; 2]);

#[derive(Debug, PartialEq)]
pub enum Push {
    Dropped,
    Pending,
    Paired(Pair),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    Eye = 10,
    Pixels = 11,
    Clock = 12,
    Maximum = 13,
    Pending = 14,
    Counter = 15,
}

/// Original service VA63316c..6331a0: wrapping delta one requires a pending eye.
pub fn sequence_gate(previous: u32, first: bool, second: bool, sequence: u32) -> (bool, u32) {
    if sequence == previous {
        (true, previous)
    } else if sequence.wrapping_sub(previous) >= 2 {
        (true, sequence)
    } else {
        (first || second, previous)
    }
}

#[derive(Default, Debug)]
pub struct Assembler {
    previous: u32,
    pending: [Option<Pending>; 2],
    maximum: Option<f64>,
    expired: u64,
}

impl Assembler {
    pub fn previous(&self) -> u32 {
        self.previous
    }
    pub fn pending(&self) -> &[Option<Pending>; 2] {
        &self.pending
    }
    pub fn maximum(&self) -> Option<f64> {
        self.maximum
    }
    pub fn expired(&self) -> u64 {
        self.expired
    }

    pub fn configure(&mut self, maximum: f64) -> Result<(), Error> {
        if !maximum.is_finite() || maximum <= 0.0 {
            return Err(Error::Maximum);
        }
        if self.pending.iter().any(Option::is_some) {
            return Err(Error::Pending);
        }
        self.maximum = Some(maximum);
        Ok(())
    }

    /// Validate completely before expiring or replacing any image. The caller
    /// supplies monotonic seconds only when freshness has been configured.
    pub fn push(&mut self, image: Image, now: Option<f64>) -> Result<Push, Error> {
        if image.eye > 1 {
            return Err(Error::Eye);
        }
        if image.pixels.len() != PIXELS {
            return Err(Error::Pixels);
        }
        let arrival = match self.maximum {
            Some(_) => Some(now.filter(|n| n.is_finite()).ok_or(Error::Clock)?),
            None => None,
        };
        let stale: [bool; 2] = std::array::from_fn(|i| {
            match (
                self.pending[i].as_ref().and_then(|p| p.arrival),
                arrival,
                self.maximum,
            ) {
                (Some(then), Some(now), Some(maximum)) => now < then || now - then > maximum,
                _ => false,
            }
        });
        let expired = self
            .expired
            .checked_add(stale.iter().filter(|v| **v).count() as u64)
            .ok_or(Error::Counter)?;
        for (i, stale) in stale.into_iter().enumerate() {
            if stale {
                self.pending[i] = None;
            }
        }
        self.expired = expired;
        let (admitted, previous) = sequence_gate(
            self.previous,
            self.pending[0].is_some(),
            self.pending[1].is_some(),
            image.frame,
        );
        self.previous = previous;
        if !admitted {
            return Ok(Push::Dropped);
        }
        let eye = image.eye as usize;
        self.pending[eye] = Some(Pending { image, arrival });
        if self.pending.iter().all(Option::is_some) {
            Ok(Push::Paired(Pair(std::array::from_fn(|i| {
                self.pending[i].take().unwrap()
            }))))
        } else {
            Ok(Push::Pending)
        }
    }

    /// Reset sequence and images, retaining configuration and expiry statistics.
    pub fn reset(&mut self) {
        self.previous = 0;
        self.pending = [None, None];
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn image(eye: u32, frame: u32) -> Image {
        Image {
            eye,
            frame,
            timestamp: frame as u64 * 1000,
            pixels: vec![eye as u8; PIXELS],
        }
    }
    #[test]
    fn wrapping_gate_and_mismatched_frame_identity() {
        assert_eq!(sequence_gate(u32::MAX, false, false, 0), (false, u32::MAX));
        assert_eq!(sequence_gate(u32::MAX, true, false, 0), (true, u32::MAX));
        assert_eq!(sequence_gate(u32::MAX, false, false, 1), (true, 1));
        assert_eq!(sequence_gate(2, false, false, 1), (true, 1));
        let mut a = Assembler::default();
        assert_eq!(a.push(image(0, 1), None), Ok(Push::Dropped));
        assert_eq!(a.push(image(0, 2), None), Ok(Push::Pending));
        assert_eq!(
            a.push(image(1, 3), None),
            Ok(Push::Paired(Pair([
                Pending {
                    image: image(0, 2),
                    arrival: None
                },
                Pending {
                    image: image(1, 3),
                    arrival: None
                }
            ])))
        );
        assert!(a.pending().iter().all(Option::is_none));
        assert_eq!(a.previous(), 2);
    }
    #[test]
    fn expiry_boundary_backward_clock_and_reset() {
        let mut a = Assembler::default();
        a.configure(0.5).unwrap();
        a.push(image(0, 2), Some(1.0)).unwrap();
        assert!(matches!(
            a.push(image(1, 2), Some(1.5)),
            Ok(Push::Paired(_))
        ));
        a.push(image(0, 2), Some(2.0)).unwrap();
        assert_eq!(a.push(image(1, 2), Some(1.9)), Ok(Push::Pending));
        assert_eq!(a.expired(), 1);
        assert_eq!(a.push(image(0, 2), Some(2.5)), Ok(Push::Pending));
        assert_eq!(a.expired(), 2);
        a.reset();
        assert_eq!(a.previous(), 0);
        assert_eq!(a.expired(), 2);
        assert_eq!(a.maximum(), Some(0.5));
        assert!(a.pending().iter().all(Option::is_none));
    }
    #[test]
    fn invalid_inputs_are_transactional() {
        let mut a = Assembler::default();
        a.configure(1.0).unwrap();
        a.push(image(0, 2), Some(0.0)).unwrap();
        let before = a.pending().clone();
        assert_eq!(a.configure(2.0), Err(Error::Pending));
        assert_eq!(a.configure(f64::NAN), Err(Error::Maximum));
        assert_eq!(a.push(image(2, 2), Some(3.0)), Err(Error::Eye));
        let mut short = image(1, 2);
        short.pixels.pop();
        assert_eq!(a.push(short, Some(3.0)), Err(Error::Pixels));
        assert_eq!(a.push(image(1, 2), Some(f64::NAN)), Err(Error::Clock));
        assert_eq!(a.push(image(1, 2), None), Err(Error::Clock));
        assert_eq!(a.pending(), &before);
        assert_eq!(a.expired(), 0);
        assert_eq!(a.previous(), 2);
    }
    #[test]
    fn replacement_and_disabled_freshness() {
        let mut a = Assembler::default();
        a.push(image(0, 0), Some(f64::NAN)).unwrap();
        a.push(image(0, u32::MAX), Some(f64::INFINITY)).unwrap();
        let Push::Paired(Pair(pair)) = a.push(image(1, 0), None).unwrap() else {
            panic!()
        };
        assert_eq!(pair[0].image.frame, u32::MAX);
        assert_eq!(pair[1].image.frame, 0);
        assert_eq!(pair[0].arrival, None);
        assert_eq!(a.expired(), 0);
    }
}
