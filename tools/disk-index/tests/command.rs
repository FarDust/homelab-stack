//! The program as a caller sees it: exit codes, JSON, a real kill.
#![cfg(target_os = "linux")]

use std::io::Write;
use std::path::Path;
use std::process::{Command, Output, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;

fn program(db: &Path, arguments: &[&str]) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_disk-index"));
    command.arg("--json").arg("--db").arg(db).args(arguments);
    command
}

fn run(db: &Path, arguments: &[&str]) -> (i32, Value) {
    answer(&program(db, arguments).output().unwrap())
}

fn answer(output: &Output) -> (i32, Value) {
    let json: Value = serde_json::from_slice(&output.stdout).unwrap();
    let code = output.status.code().unwrap();
    assert_eq!(json["exit_code"], code);
    assert_eq!(json["schema_version"], "1.0");
    (code, json)
}

#[test]
fn every_status_has_its_exit_code() {
    let space = tempfile::tempdir().unwrap();
    let db = space.path().join("state/index.sqlite");
    let tree = space.path().join("tree");
    std::fs::create_dir_all(tree.join("a/b")).unwrap();
    std::fs::write(tree.join("a/file"), [1; 5000]).unwrap();
    let root = tree.to_str().unwrap();

    let (code, json) = run(&db, &["query", "--path", root]);
    assert_eq!((code, &json["code"]), (1, &Value::from("no_index")));
    let (code, json) = run(&db, &["refresh", "--path", root]);
    assert_eq!((code, &json["code"]), (1, &Value::from("no_index")));
    assert!(!db.exists());

    let (code, json) = run(&db, &["scan", "--root", root, "--max-calls", "1"]);
    assert_eq!((code, &json["status"]), (10, &Value::from("partial")));
    assert_eq!(json["stopped_by"], "call_budget");
    let (code, _) = run(&db, &["query", "--path", root]);
    assert_eq!(code, 10);

    let (code, json) = run(&db, &["scan", "--root", root]);
    assert_eq!((code, &json["status"]), (0, &Value::from("complete")));
    let (code, json) = run(&db, &["query", "--path", root, "--depth", "1"]);
    assert_eq!(code, 0);
    assert_eq!(json["trees"].as_array().unwrap().len(), 2);
    assert_eq!(json["trees"][0]["sums"]["entries"], 3);
    let (code, json) = run(&db, &["query", "--path", root, "--max-age", "-1"]);
    assert_eq!((code, &json["status"]), (11, &Value::from("stale")));

    let (code, json) = run(&db, &["query", "--path", "/not/there"]);
    assert_eq!((code, &json["code"]), (1, &Value::from("not_indexed")));
    let (code, json) = run(&db, &["query", "--path", "relative"]);
    assert_eq!((code, &json["code"]), (1, &Value::from("invalid_input")));
    let (code, json) = run(
        &db,
        &["scan", "--root", tree.join("a/file").to_str().unwrap()],
    );
    assert_eq!((code, &json["code"]), (1, &Value::from("not_a_directory")));

    let (code, json) = run(&db, &["export"]);
    assert_eq!(code, 0);
    assert_eq!(json["roots"][0]["last_scan"]["state"], "complete");
    assert_eq!(json["roots"][0]["root"]["path"]["text"], root);
}

#[test]
fn a_file_of_another_program_is_left_alone() {
    let space = tempfile::tempdir().unwrap();
    let db = space.path().join("other.sqlite");
    let other = rusqlite::Connection::open(&db).unwrap();
    other.execute_batch("CREATE TABLE precious (x)").unwrap();
    drop(other);
    let before = std::fs::read(&db).unwrap();
    let (code, json) = run(&db, &["scan", "--root", space.path().to_str().unwrap()]);
    assert_eq!((code, &json["code"]), (1, &Value::from("index_unusable")));
    assert_eq!(std::fs::read(&db).unwrap(), before);
}

#[test]
fn docker_sizes_are_replaced_as_a_whole() {
    let space = tempfile::tempdir().unwrap();
    let db = space.path().join("index.sqlite");
    let put = |text: &str| {
        let mut child = program(&db, &["docker-sizes", "put"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(text.as_bytes())
            .unwrap();
        answer(&child.wait_with_output().unwrap())
    };
    let (code, _) = put(r#"{"observed_at": 100, "sizes": [
            {"object": "image", "id": "sha256:aa", "size_bytes": 900, "shared_bytes": 400},
            {"object": "container", "id": "bb", "size_bytes": 5}]}"#);
    assert_eq!(code, 0);
    put(
        r#"{"observed_at": 200, "sizes": [{"object": "image", "id": "sha256:cc", "size_bytes": 7}]}"#,
    );
    let (_, json) = run(&db, &["docker-sizes", "list"]);
    assert_eq!(json["observed_at"], 200);
    assert_eq!(json["sizes"].as_array().unwrap().len(), 1);
    let (code, json) = put(r#"{"observed_at": 300, "sizes": [{"object": "image"}]}"#);
    assert_eq!((code, &json["code"]), (1, &Value::from("invalid_input")));
    assert_eq!(run(&db, &["docker-sizes", "list"]).1["observed_at"], 200);
}

#[test]
fn a_killed_scan_leaves_a_usable_index() {
    let space = tempfile::tempdir().unwrap();
    let db = space.path().join("index.sqlite");
    let tree = space.path().join("tree");
    for n in 0..2000 {
        std::fs::create_dir_all(tree.join(format!("d{n}"))).unwrap();
    }
    let root = tree.to_str().unwrap();
    // 2001 directories at 100 calls per second take 20 s; the first batch is stored after 5 s.
    let mut scan = program(&db, &["scan", "--root", root, "--max-iops", "100"])
        .stdout(Stdio::null())
        .spawn()
        .unwrap();
    let start = Instant::now();
    loop {
        std::thread::sleep(Duration::from_millis(200));
        assert!(start.elapsed() < Duration::from_secs(15), "no batch came");
        if db.exists() && run(&db, &["query", "--path", root]).0 == 10 {
            break;
        }
    }
    let (code, json) = run(&db, &["scan", "--root", root]);
    assert_eq!(
        (code, &json["status"]),
        (12, &Value::from("already_running"))
    );
    assert_eq!(json["running"]["pid"], scan.id());
    scan.kill().unwrap();
    scan.wait().unwrap();

    let (code, json) = run(&db, &["query", "--path", root]);
    assert_eq!((code, &json["status"]), (10, &Value::from("partial")));
    let (code, json) = run(&db, &["scan", "--root", root, "--max-iops", "0"]);
    assert_eq!(code, 0);
    let listed = json["counters"]["directories_listed"].as_u64().unwrap();
    assert!(
        listed < 1900,
        "it went on instead of starting again: {listed}"
    );
    assert_eq!(json["tree"]["sums"]["directories"], 2000);
}

#[test]
fn the_views_give_a_reader_paths_and_sums() {
    let space = tempfile::tempdir().unwrap();
    let db = space.path().join("index.sqlite");
    let tree = space.path().join("tree");
    std::fs::create_dir_all(tree.join("a/b")).unwrap();
    std::fs::write(tree.join("a/b/file"), [1; 5000]).unwrap();
    run(&db, &["scan", "--root", tree.to_str().unwrap()]);
    let reader =
        rusqlite::Connection::open_with_flags(&db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
            .unwrap();
    let (path, files, complete): (Vec<u8>, i64, bool) = reader
        .query_row(
            "SELECT p.path, d.files, d.complete FROM v_directory_path p JOIN v_directory d USING (directory_id)
             WHERE d.name = CAST('b' AS BLOB)",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    assert_eq!(path, tree.join("a/b").to_str().unwrap().as_bytes());
    assert_eq!((files, complete), (1, true));
    for view in ["v_root", "v_large_file", "v_docker_size", "v_scan"] {
        reader
            .prepare(&format!("SELECT * FROM {view}"))
            .unwrap()
            .query([])
            .unwrap()
            .next()
            .unwrap();
    }
}
