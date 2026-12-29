//! Runs the prototype queue in the foreground, controlled by lines on standard input.
use rkb::{Policy, Result, Service};
use std::{
    env,
    io::{self, Write},
    path::PathBuf,
    process,
};

const HELP: &str = "rkb-queue --store DIR --socket-dir DIR --peer-uid UID [--write SLUG]... [--read SLUG]... [--inbox SLUG=DIR]...
commands on standard input: open SLUG | hold SLUG | stop";

fn say(line: &str) {
    // Losing the output must not end the service without cleaning up.
    let _ = writeln!(io::stdout(), "{line}");
}
fn obey(service: &Service, line: &str) -> Result<String> {
    match line.split_once(' ') {
        Some(("open", slug)) => service.open(slug).map(|_| format!("open {slug}")),
        Some(("hold", slug)) => service.hold(slug).map(|left| match left {
            0 => format!("drained {slug}"),
            _ => format!("draining {slug} {left}"),
        }),
        _ => Err("unknown command, use open SLUG, hold SLUG or stop".into()),
    }
}
fn run() -> Result<()> {
    let (mut store, mut socket_dir, mut peer) = (None, None, None);
    let (mut projects, mut read_only) = (Vec::new(), Vec::new());
    let mut inboxes = Vec::new();
    let mut args = env::args_os().skip(1);
    while let Some(option) = args.next() {
        let value = args.next().ok_or(HELP)?;
        match option.to_str() {
            Some("--store") if store.is_none() => store = Some(PathBuf::from(value)),
            Some("--socket-dir") if socket_dir.is_none() => socket_dir = Some(PathBuf::from(value)),
            Some("--peer-uid") if peer.is_none() => {
                let uid = value.to_str().and_then(|v| v.parse::<u32>().ok());
                peer = Some(uid.ok_or("invalid user id")?);
            }
            Some(access @ ("--write" | "--read")) => {
                let list = if access == "--write" { &mut projects } else { &mut read_only };
                list.push(value.into_string().map_err(|_| "arguments must be UTF-8")?)
            }
            Some("--inbox") => {
                let value = value.into_string().map_err(|_| "arguments must be UTF-8")?;
                let (slug, folder) = value.split_once('=').ok_or(HELP)?;
                inboxes.push((slug.to_string(), PathBuf::from(folder)));
            }
            _ => return Err(HELP.into()),
        }
    }
    let (store, socket_dir) = (store.ok_or(HELP)?, socket_dir.ok_or(HELP)?);
    let policy = Policy {
        store: &store,
        socket_dir: &socket_dir,
        peer: peer.ok_or(HELP)?,
        projects: &projects,
    };
    let service = Service::start_with(&policy, &read_only, &inboxes)?;
    say("ready, every project is held");
    for line in io::stdin().lines() {
        match line.as_deref() {
            Ok("stop") | Err(_) => break,
            Ok(line) => match obey(&service, line) {
                Ok(done) => say(&done),
                Err(e) => say(&format!("error: {e}")),
            },
        }
    }
    service.stop()?;
    say("stopped");
    Ok(())
}
fn main() {
    // A thread that fails would leave requests waiting for ever. Ending the process makes them unknown instead.
    let report = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        report(info);
        process::abort();
    }));
    if let Err(e) = run() {
        eprintln!("rkb-queue: {e}");
        process::exit(1);
    }
}
