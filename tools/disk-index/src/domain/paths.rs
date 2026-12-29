//! Absolute Unix paths as bytes: a name need not be UTF-8.

/// `parent/name`, without a double slash below `/`.
pub fn join(parent: &[u8], name: &[u8]) -> Vec<u8> {
    let mut path = Vec::with_capacity(parent.len() + name.len() + 1);
    path.extend_from_slice(parent);
    if path.last() != Some(&b'/') {
        path.push(b'/');
    }
    path.extend_from_slice(name);
    path
}

/// The names between `base` and `path`, or `None` when `path` is not inside `base`. Equal paths give no names.
pub fn relative<'a>(base: &[u8], path: &'a [u8]) -> Option<Vec<&'a [u8]>> {
    let rest = path.strip_prefix(base)?;
    if !(rest.is_empty() || rest.starts_with(b"/") || base == b"/") {
        return None;
    }
    Some(
        rest.split(|byte| *byte == b'/')
            .filter(|name| !name.is_empty())
            .collect(),
    )
}

/// One spelling per path: absolute, no empty, `.` or `..` component and no trailing slash.
pub fn normalize(path: &[u8]) -> Option<Vec<u8>> {
    if !path.starts_with(b"/") || path.contains(&0) {
        return None;
    }
    let mut clean = vec![b'/'];
    for name in path.split(|byte| *byte == b'/') {
        match name {
            b"" | b"." => {}
            b".." => return None,
            _ => clean = join(&clean, name),
        }
    }
    Some(clean)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_path_has_one_spelling() {
        assert_eq!(normalize(b"/a//b/./c/"), Some(b"/a/b/c".to_vec()));
        assert_eq!(normalize(b"/"), Some(b"/".to_vec()));
        assert_eq!(normalize(b"a/b"), None);
        assert_eq!(normalize(b"/a/../b"), None);
    }

    #[test]
    fn relative_compares_whole_names() {
        assert_eq!(relative(b"/a", b"/ab"), None);
        assert_eq!(relative(b"/a", b"/a"), Some(vec![]));
        assert_eq!(relative(b"/", b"/a/b"), Some(vec![&b"a"[..], &b"b"[..]]));
    }
}
