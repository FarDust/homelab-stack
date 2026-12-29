//! openGym's own answers, and the keeper's metrics page.
use std::net::SocketAddr;
use std::time::Duration;

use anyhow::{Context, Result};
use axum::{Router, http::header::CONTENT_TYPE, routing::get};
use reqwest::StatusCode;
use tokio::sync::watch;

use crate::domain::exposure::PublicConfig;
use crate::domain::metrics::Metrics;

#[derive(Clone, Debug)]
pub struct AppClient {
    base: String,
    client: reqwest::Client,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct AppHealth {
    pub up: bool,
    pub writable: bool,
}

impl AppClient {
    pub fn new(port: u16) -> Result<Self> {
        let client = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(5))
            .build()?;
        Ok(Self {
            base: format!("http://127.0.0.1:{port}"),
            client,
        })
    }

    /// openGym answers 503 when it cannot write its data directory; it is running all the same.
    pub async fn health(&self) -> AppHealth {
        match self
            .client
            .get(format!("{}/api/health", self.base))
            .send()
            .await
        {
            Ok(answer) => AppHealth {
                up: true,
                writable: answer.status() == StatusCode::OK,
            },
            Err(_) => AppHealth {
                up: false,
                writable: false,
            },
        }
    }

    pub async fn public_config(&self) -> Result<PublicConfig> {
        let answer = self
            .client
            .get(format!("{}/api/config", self.base))
            .send()
            .await?
            .error_for_status()?;
        answer
            .json()
            .await
            .context("openGym's /api/config has an unexpected shape")
    }
}

pub async fn serve_metrics(address: SocketAddr, metrics: watch::Receiver<Metrics>) -> Result<()> {
    let page = get(move || {
        let text = metrics.borrow().render();
        async move { ([(CONTENT_TYPE, "text/plain; version=0.0.4")], text) }
    });
    let listener = tokio::net::TcpListener::bind(address)
        .await
        .with_context(|| format!("cannot listen on {address}"))?;
    axum::serve(listener, Router::new().route("/metrics", page))
        .await
        .context("the metrics server stopped")
}
