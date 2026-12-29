//! Use cases: scan or refresh a tree, answer a question. The filesystem, the clock and the host are ports.
//!
//! The SQLite store is used directly: the index file and its views are the product, not a detail to swap.

pub mod budget;
pub mod ports;
pub mod query;
pub mod scan;
