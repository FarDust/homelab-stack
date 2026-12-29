//! The committed schema is the one the types give.

#[test]
fn the_committed_schema_is_current() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/schema/disk-index.v1.schema.json"
    );
    let committed = std::fs::read_to_string(path).unwrap();
    let current = serde_json::to_string_pretty(&disk_index::contract::schema()).unwrap() + "\n";
    assert!(
        committed == current,
        "run `disk-index schema > schema/disk-index.v1.schema.json`"
    );
}
