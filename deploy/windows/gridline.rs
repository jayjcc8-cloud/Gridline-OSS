// Keep the caller's directory, Unicode arguments, standard streams and exit code.
use std::{env, io, process::{self, Command}};

fn main() -> io::Result<()> {
    let exe = env::current_exe()?;
    let python = exe.parent().unwrap().parent().unwrap().join("python/python.exe");
    let status = Command::new(python)
        .args(["-IB", "-m", "src"])
        .args(env::args_os().skip(1))
        .status()?;
    process::exit(status.code().unwrap_or(1))
}
