//! Thin entry point: the crate's composition root is `disk_index::cli`.

fn main() -> std::process::ExitCode {
    disk_index::cli::main()
}
