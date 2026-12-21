fn main() {
    let result = if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("check-media")) {
        praxis_relay::check_media()
    } else {
        run()
    };
    if let Err(error) = result {
        eprintln!("Praxis Relay: {error:#}");
        std::process::exit(1);
    }
}

#[tokio::main]
async fn run() -> anyhow::Result<()> {
    praxis_relay::cli_main().await
}
