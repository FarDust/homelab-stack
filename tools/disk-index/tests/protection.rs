//! Protected data has no reclaimable bytes and says why.
#![cfg(target_os = "linux")]

mod support;

use std::fs;
use std::path::Path;

use disk_index::contract::{ProtectionState, Status};
use disk_index::domain::protection::{ProtectionRule, protected_file, protected_path};
use serde_json::Value;
use support::Fixture;

fn rule(value: &Value) -> Option<ProtectionRule> {
    serde_json::from_value(value.clone()).unwrap()
}

/// `bench/check_protection.py` runs the same file through the rules of node-retention.
#[test]
fn the_shared_cases_hold() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../shared/protection_cases.json"
    );
    let cases: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    let files = cases["files"].as_array().unwrap();
    let directories = cases["directories"].as_array().unwrap();
    assert!(files.len() > 60 && directories.len() > 50);
    for case in files {
        let (folder, name) = case[0].as_str().unwrap().rsplit_once('/').unwrap();
        let size = case[1].as_i64().unwrap();
        let found = protected_file(folder.as_bytes(), name.as_bytes(), size);
        assert_eq!(found, rule(&case[2]), "{case}");
    }
    for case in directories {
        let found = protected_path(case[0].as_str().unwrap().as_bytes());
        assert_eq!(found.as_ref().map(|it| it.rule), rule(&case[1]), "{case}");
        let by = found.map(|it| String::from_utf8(it.path.into()).unwrap());
        assert_eq!(by.as_deref(), case[2].as_str(), "{case}");
    }
}

#[track_caller]
fn assert_kept(space: &Fixture, tree: &Path, rule: ProtectionRule, by: &Path) {
    let (status, answer) = space.query(tree, 0);
    assert_eq!(status, Status::Complete);
    let found = &answer.trees[0];
    assert_eq!(found.protection.state, ProtectionState::Protected);
    assert_eq!(found.protection.rule, Some(rule));
    let path = found.protection.path.as_ref().unwrap();
    assert_eq!(path.text.as_deref(), by.to_str());
    let sums = found.sums.as_ref().unwrap();
    assert_eq!(sums.reclaimable_bytes, None);
    assert!(sums.allocated_bytes > 0);
}

#[track_caller]
fn assert_free(space: &Fixture, tree: &Path) {
    let found = space.tree(tree);
    assert_eq!(found.protection.state, ProtectionState::NoneFound);
    assert!(found.sums.unwrap().reclaimable_bytes.unwrap() > 0);
}

#[test]
fn a_tree_that_holds_protected_data_has_no_reclaimable_bytes() {
    let space = Fixture::new();
    let weights = space.file("a/deep/own.safetensors", 5000);
    let world = space.file("b/region/r.0.0.mca", 5000);
    space.file("c/.cache/torch/data", 5000);
    let plain = space.file("d/deep/data", 5000);
    space.scan();
    let deep = space.path("a/deep");
    for tree in [space.path("a"), deep.clone(), space.root()] {
        assert_kept(&space, &tree, ProtectionRule::ModelWeights, &weights);
    }
    assert_kept(
        &space,
        &space.path("b"),
        ProtectionRule::WorldOrSave,
        &world,
    );
    let folder = space.path("c/.cache/torch");
    for tree in ["c", "c/.cache/torch"] {
        assert_kept(
            &space,
            &space.path(tree),
            ProtectionRule::ModelFolder,
            &folder,
        );
    }
    assert_free(&space, &space.path("d"));

    // The state follows the files, up and down.
    fs::rename(&weights, space.path("a/deep/own.txt")).unwrap();
    fs::rename(&plain, space.path("d/deep/data.gguf")).unwrap();
    space.scan();
    assert_free(&space, &space.path("a"));
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn a_second_link_with_a_protected_name_keeps_the_tree() {
    let space = Fixture::new();
    let file = space.file("t/a/data", 5000);
    space.dir("t/b");
    let second = space.path("t/b/m.gguf");
    fs::hard_link(&file, &second).unwrap();
    space.scan();
    assert_kept(
        &space,
        &space.path("t"),
        ProtectionRule::ModelWeights,
        &second,
    );
}

#[test]
fn a_new_name_of_a_folder_above_changes_the_decision() {
    let space = Fixture::new();
    space.file("node_modules/pkg/deep/m.onnx", 5000);
    space.file("work/models/unet/large", 11 * 1024 * 1024);
    space.scan();
    assert_free(&space, &space.path("node_modules"));
    assert_free(&space, &space.path("work"));
    fs::rename(space.path("node_modules"), space.path("mine")).unwrap();
    fs::rename(space.path("work"), space.path("ComfyUI")).unwrap();
    space.scan();
    for (tree, by) in [
        ("mine", "mine/pkg/deep/m.onnx"),
        ("ComfyUI", "ComfyUI/models/unet/large"),
    ] {
        let by = space.path(by);
        assert_kept(&space, &space.path(tree), ProtectionRule::ModelWeights, &by);
    }
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn a_refresh_that_finds_protected_data_tells_the_trees_above_at_once() {
    let space = Fixture::new();
    space.file("a/b/data", 5000);
    space.scan();
    assert_free(&space, &space.path("a"));
    let save = space.file("a/b/game.sav", 5000);
    space.refresh(&space.path("a/b"));
    for tree in [space.path("a/b"), space.path("a"), space.root()] {
        assert_kept(&space, &tree, ProtectionRule::WorldOrSave, &save);
    }
    space.scan();
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn a_large_file_row_says_whether_it_is_protected() {
    let space = Fixture::new();
    space.file("big/disk.img", 65 * 1024 * 1024);
    space.file("big/model.bin", 66 * 1024 * 1024);
    space.scan();
    let (_, answer) = space.query(&space.root(), 0);
    let states: Vec<_> = answer
        .large_files
        .iter()
        .map(|file| file.protection.state)
        .collect();
    assert_eq!(
        states,
        [ProtectionState::Protected, ProtectionState::NoneFound]
    );
}
