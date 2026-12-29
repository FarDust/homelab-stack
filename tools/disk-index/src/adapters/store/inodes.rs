//! Sorted inode numbers in a few bytes each: the difference to the one before, as LEB128.

pub(super) fn encode(sorted: &[u64]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(sorted.len() * 2);
    let mut last = 0;
    for ino in sorted {
        let mut rest = ino - last;
        last = *ino;
        while rest >= 0x80 {
            bytes.push((rest as u8 & 0x7f) | 0x80);
            rest >>= 7;
        }
        bytes.push(rest as u8);
    }
    bytes
}

/// `None` when the bytes are not a list that `encode` wrote.
pub(super) fn decode(bytes: &[u8]) -> Option<Vec<u64>> {
    let mut inodes = Vec::new();
    let (mut last, mut value, mut shift) = (0_u64, 0_u64, 0_u32);
    for byte in bytes {
        let part = u64::from(byte & 0x7f);
        if shift > 63 || (part << shift) >> shift != part {
            return None;
        }
        value |= part << shift;
        shift += 7;
        if byte & 0x80 == 0 {
            last = last.checked_add(value)?;
            inodes.push(last);
            (value, shift) = (0, 0);
        }
    }
    (shift == 0).then_some(inodes)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_list_survives() {
        for list in [vec![], vec![0], vec![1, 127, 128, 300, 1 << 40, u64::MAX]] {
            assert_eq!(decode(&encode(&list)), Some(list));
        }
        assert_eq!(decode(&[0x80]), None);
    }
}
