use std::process::ExitCode;

use clap::Parser;

#[tokio::main(flavor = "current_thread")]
async fn main() -> ExitCode {
    opengym_keeper::cli::run(opengym_keeper::cli::Cli::parse()).await
}
