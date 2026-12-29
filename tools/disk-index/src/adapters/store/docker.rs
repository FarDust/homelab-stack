//! Sizes that a caller took from one answer of the Docker API. The scanner never calls Docker.

use rusqlite::{TransactionBehavior, params};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

use super::{Store, StoreError};

#[derive(
    Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize, JsonSchema,
)]
#[serde(rename_all = "snake_case")]
pub enum DockerObject {
    Image,
    Container,
    Volume,
}

impl DockerObject {
    fn name(self) -> &'static str {
        match self {
            Self::Image => "image",
            Self::Container => "container",
            Self::Volume => "volume",
        }
    }

    fn from_name(name: &str) -> Option<Self> {
        [Self::Image, Self::Container, Self::Volume]
            .into_iter()
            .find(|object| object.name() == name)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct DockerSize {
    pub object: DockerObject,
    /// Image or container id, or volume name, exactly as Docker returned it.
    pub id: String,
    pub size_bytes: u64,
    /// Part of `size_bytes` that other images share; absent when Docker did not say.
    #[serde(default)]
    pub shared_bytes: Option<u64>,
}

impl Store {
    /// Replaces the stored sizes with one complete answer, so that a removed image does not linger.
    pub fn replace_docker_sizes(
        &mut self,
        sizes: &[DockerSize],
        observed_at: i64,
    ) -> Result<(), StoreError> {
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        transaction.execute("DELETE FROM docker_size", [])?;
        {
            let mut insert = transaction.prepare(
                "INSERT INTO docker_size (object, id, size, shared, observed_at) VALUES (?1, ?2, ?3, ?4, ?5)",
            )?;
            for size in sizes {
                insert.execute(params![
                    size.object.name(),
                    size.id,
                    size.size_bytes.cast_signed(),
                    size.shared_bytes.map(u64::cast_signed),
                    observed_at
                ])?;
            }
        }
        transaction.commit()?;
        Ok(())
    }

    /// The stored sizes and when they were observed.
    pub fn docker_sizes(&self) -> Result<(Vec<DockerSize>, Option<i64>), StoreError> {
        let mut observed = None;
        let mut statement = self.connection.prepare(
            "SELECT object, id, size, shared, observed_at FROM docker_size ORDER BY size DESC, id",
        )?;
        let mut rows = statement.query([])?;
        let mut sizes = Vec::new();
        while let Some(row) = rows.next()? {
            let object: String = row.get(0)?;
            observed = Some(row.get(4)?);
            sizes.push(DockerSize {
                object: DockerObject::from_name(&object)
                    .ok_or(StoreError::Corrupt("docker_size.object"))?,
                id: row.get(1)?,
                size_bytes: row.get::<_, i64>(2)?.cast_unsigned(),
                shared_bytes: row.get::<_, Option<i64>>(3)?.map(i64::cast_unsigned),
            });
        }
        Ok((sizes, observed))
    }
}
