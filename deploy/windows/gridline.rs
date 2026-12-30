#![windows_subsystem = "windows"]

// The desktop shortcut launches a fixed application. Never relay shell arguments.
use std::{env, io, os::windows::process::CommandExt, process::{self, Command}};

fn main() -> io::Result<()> {
    let exe = env::current_exe()?;
    let root = exe.parent().unwrap();
    let status = Command::new(root.join("python/python.exe"))
        .args(["-IB", "-m", "src.desktop"])
        .current_dir(root)
        .creation_flags(0x08000000) // CREATE_NO_WINDOW
        .status()?;
    process::exit(status.code().unwrap_or(1))
}
