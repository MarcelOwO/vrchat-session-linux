use crate::{Error, Result};
use std::path::PathBuf;

fn state_directory(
    state_home: Option<PathBuf>,
    home: impl FnOnce() -> Option<PathBuf>,
) -> Result<PathBuf> {
    let state = if let Some(state) = state_home.filter(|path| path.is_absolute()) {
        state
    } else {
        let home = home().ok_or(Error::Invalid(
            "could not determine the user state directory for tracker settings",
        ))?;
        // Python's Path.home() resolves an explicitly empty HOME to the root.
        if home.as_os_str().is_empty() {
            PathBuf::from("/.local/state")
        } else {
            home.join(".local/state")
        }
    };
    Ok(state.join("sranipal-linux"))
}

pub fn setting_directory(directory: Option<PathBuf>, name: &str) -> Result<PathBuf> {
    if let Some(directory) = directory {
        return Ok(directory);
    }
    let state = state_directory(
        std::env::var_os("XDG_STATE_HOME").map(PathBuf::from),
        || {
            std::env::var_os("HOME")
                .map(PathBuf::from)
                .or_else(std::env::home_dir)
        },
    )?;
    Ok(state.join(name))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_directory_matches_xdg_and_home_state_locations() {
        assert_eq!(
            state_directory(Some("/custom".into()), || None).unwrap(),
            PathBuf::from("/custom/sranipal-linux")
        );
        for xdg in [None, Some("".into()), Some("relative".into())] {
            assert_eq!(
                state_directory(xdg, || Some("/home/tracker".into())).unwrap(),
                PathBuf::from("/home/tracker/.local/state/sranipal-linux")
            );
        }
        assert_eq!(
            state_directory(None, || Some(PathBuf::new())).unwrap(),
            PathBuf::from("/.local/state/sranipal-linux")
        );
        assert!(state_directory(None, || None).is_err());
    }
}
