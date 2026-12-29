//! Short text for a person. Programs read the JSON answer.

use std::fmt::Write;

use crate::contract::{Answer, Document, PathName, Protection, ScanAnswer, Tree};

pub fn render(document: &Document) -> String {
    let mut out = String::new();
    // Writing to a String cannot fail.
    let _ = write(&mut out, document);
    out.trim_end().to_owned()
}

fn write(out: &mut String, document: &Document) -> std::fmt::Result {
    writeln!(out, "status: {:?}", document.status)?;
    match &document.answer {
        Answer::Query(answer) => {
            for item in &answer.trees {
                tree(out, item)?;
            }
            for file in &answer.large_files {
                writeln!(
                    out,
                    "{:>10}  {}{}",
                    size(file.allocated_bytes),
                    name(&file.path),
                    kept(&file.protection)
                )?;
            }
            skipped(out, &answer.skipped_filesystems)?;
            if answer.truncated {
                writeln!(out, "more directories were left out (--limit)")?;
            }
        }
        Answer::Scan(answer) | Answer::Refresh(answer) => scan(out, answer)?,
        Answer::Export(answer) => {
            for summary in &answer.roots {
                tree(out, &summary.root)?;
                skipped(out, &summary.skipped_filesystems)?;
            }
        }
        Answer::DockerSizes(answer) => {
            for item in &answer.sizes {
                let bytes = i64::try_from(item.size_bytes).unwrap_or(i64::MAX);
                writeln!(out, "{:>10}  {:?} {}", size(bytes), item.object, item.id)?;
            }
        }
        Answer::Error(error) => writeln!(out, "{}", error.message)?,
    }
    Ok(())
}

fn scan(out: &mut String, answer: &ScanAnswer) -> std::fmt::Result {
    if let Some(running) = &answer.running {
        return writeln!(
            out,
            "process {} is scanning this disk; the existing index stays in use",
            running.pid
        );
    }
    if let Some(item) = &answer.tree {
        tree(out, item)?;
    }
    skipped(out, &answer.skipped_filesystems)?;
    if let Some(reason) = answer.stopped_by {
        writeln!(
            out,
            "stopped by {reason:?}; {} known directories not reached, the next run goes on",
            answer.unvisited_directories
        )?;
    }
    if let Some(counters) = &answer.counters {
        writeln!(
            out,
            "{} checked, {} unchanged, {} listed, {} calls in {:.1} s",
            counters.directories_checked,
            counters.directories_unchanged,
            counters.directories_listed,
            counters.stat_calls + counters.listing_calls,
            counters.elapsed_ms as f64 / 1000.0
        )?;
    }
    Ok(())
}

fn tree(out: &mut String, item: &Tree) -> std::fmt::Result {
    let bytes = item
        .sums
        .as_ref()
        .map_or_else(|| "?".to_owned(), |sums| size(sums.allocated_bytes));
    write!(out, "{bytes:>10}  {}", name(&item.path))?;
    if !item.complete {
        write!(
            out,
            "  [incomplete: {} directories, {} entries]",
            item.missing_directories, item.unreadable_entries
        )?;
    }
    if item.staleness.unavailable_since.is_some() {
        write!(out, "  [its filesystem is not there; old figures]")?;
    }
    writeln!(out, "{}", kept(&item.protection))
}

fn kept(protection: &Protection) -> String {
    match (protection.rule, &protection.path) {
        (Some(rule), Some(path)) => format!("  [protected, {rule:?}: {}]", name(path)),
        _ => String::new(),
    }
}

fn skipped(out: &mut String, paths: &[PathName]) -> std::fmt::Result {
    for path in paths {
        writeln!(out, "not entered, another filesystem: {}", name(path))?;
    }
    Ok(())
}

fn name(path: &PathName) -> String {
    match &path.text {
        Some(text) => text.escape_debug().to_string(),
        None => format!("base64:{}", path.base64),
    }
}

fn size(bytes: i64) -> String {
    let mut value = bytes as f64;
    let mut units = ["B", "KiB", "MiB", "GiB"].into_iter();
    let mut unit = units.next().unwrap_or("B");
    for next in units {
        if value < 1024.0 {
            break;
        }
        value /= 1024.0;
        unit = next;
    }
    format!("{value:.1} {unit}")
}
