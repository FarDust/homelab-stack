//! openGym only warns when an OIDC setting is wrong and then runs without it, so its public answer is checked.
use serde::Deserialize;

#[derive(Debug, Deserialize)]
pub struct PublicConfig {
    pub invite_only: bool,
    pub allow_guest: bool,
    #[serde(default)]
    pub password_login: bool,
    pub oidc: Option<OidcConfig>,
}

#[derive(Debug, Deserialize)]
pub struct OidcConfig {
    #[serde(default)]
    pub only: bool,
}

/// Every way in that is open although it should be closed.
pub fn open_doors(config: &PublicConfig) -> Vec<&'static str> {
    let mut out = Vec::new();
    if !config.oidc.as_ref().is_some_and(|o| o.only) {
        out.push("OIDC is off or not the only way in");
    }
    if !config.invite_only {
        out.push("sign-up needs no invite");
    }
    if config.allow_guest {
        out.push("guest mode is on");
    }
    if config.password_login {
        out.push("password sign-in is on");
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn doors(json: &str) -> usize {
        open_doors(&serde_json::from_str(json).unwrap()).len()
    }

    #[test]
    fn only_the_closed_configuration_passes() {
        assert_eq!(
            doors(r#"{"invite_only":true,"allow_guest":false,"oidc":{"label":"x","only":true}}"#),
            0
        );
        assert_eq!(doors(r#"{"invite_only":true,"allow_guest":false}"#), 1);
        assert_eq!(
            doors(r#"{"invite_only":true,"allow_guest":false,"oidc":{"label":"x"}}"#),
            1
        );
        assert_eq!(
            doors(r#"{"invite_only":false,"allow_guest":true,"password_login":true}"#),
            4
        );
    }

    #[test]
    fn a_missing_answer_is_an_error_not_a_pass() {
        assert!(serde_json::from_str::<PublicConfig>(r#"{"oidc":{"only":true}}"#).is_err());
    }
}
