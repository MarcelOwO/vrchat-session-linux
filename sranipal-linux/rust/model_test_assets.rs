// Keep test CLI discovery in sync with sranipal_linux.model_assets.asset_root.
// Production binaries receive an explicit --assets path.
use std::path::PathBuf;

pub fn root() -> PathBuf {
    if let Some(value) = std::env::var_os("SRANIPAL_LINUX_ASSETS").filter(|p| !p.is_empty()) {
        let path = PathBuf::from(value);
        assert!(path.is_absolute(), "SRANIPAL_LINUX_ASSETS must be absolute");
        return path;
    }
    let data = std::env::var_os("XDG_DATA_HOME")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .unwrap_or_else(|| {
            PathBuf::from(std::env::var_os("HOME").expect("Set HOME or SRANIPAL_LINUX_ASSETS"))
                .join(".local/share")
        });
    data.join("sranipal-linux/assets")
}
