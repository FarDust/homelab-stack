//! Keeps openGym's file state safe while the application can only store files.
//! As decided in docs/adr/opengym_stack_adr.md of the repository root.
pub mod adapters;
pub mod application;
pub mod cli;
pub mod config;
pub mod domain;
