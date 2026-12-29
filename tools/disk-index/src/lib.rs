//! One bounded filesystem scan, a persistent index and typed answers for disk cleaners.
//!
//! What an unchanged directory proves, and what it does not, is decided in docs/adr/disk_index_adr.md.

pub mod adapters;
pub mod application;
pub mod cli;
pub mod contract;
pub mod domain;
