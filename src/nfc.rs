//! Unicode normalization form C, as `unicodedata.normalize("NFC", ...)` of Python gives it to `rkb-mcp`.
//!
//! `tests/nfc_table.py` makes `nfc.txt` from Python's `unicodedata` for Unicode 15.0 (data: LICENSE-UNICODE): every canonical decomposition, with `!` if NFC never
//! composes it again, then the ranges of characters with a combining class. Unicode never changes either for a character
//! that it has. Later characters are left as they are.
use std::{borrow::Cow, collections::HashMap, sync::OnceLock};

#[derive(Default)]
struct Tables {
    parts: HashMap<char, (char, Option<char>)>,
    whole: HashMap<(char, char), char>,
    ranges: Vec<(char, char, u8)>,
}
fn tables() -> &'static Tables {
    static TABLES: OnceLock<Tables> = OnceLock::new();
    TABLES.get_or_init(|| {
        let hex = |x: &str| u32::from_str_radix(x, 16).ok().and_then(char::from_u32).expect("valid table");
        let mut t = Tables::default();
        for item in include_str!("nfc.txt").split_ascii_whitespace() {
            if let Some((c, parts)) = item.split_once('=') {
                let (c, kept) = (hex(c), parts.trim_end_matches('!'));
                let (first, second) = kept.split_once('+').map_or_else(|| (hex(kept), None), |(a, b)| (hex(a), Some(hex(b))));
                t.parts.insert(c, (first, second));
                if let (Some(second), true) = (second, kept == parts) {
                    t.whole.insert((first, second), c);
                }
            } else {
                let (range, class) = item.split_once(':').expect("valid table");
                let (from, to) = range.split_once('-').expect("valid table");
                t.ranges.push((hex(from), hex(to), class.parse().expect("valid table")));
            }
        }
        t
    })
}

// Hangul syllables are composed by arithmetic: a leading consonant, a vowel and perhaps a trailing consonant.
const S: u32 = 0xAC00;
const L: u32 = 0x1100;
const V: u32 = 0x1161;
const T: u32 = 0x11A7;

fn decompose(t: &Tables, c: char, out: &mut Vec<(char, u8)>) {
    let code = c as u32;
    if let Some(at) = code.checked_sub(S).filter(|at| *at < 11172) {
        let tail = Some(T + at % 28).filter(|x| *x != T);
        let jamo = [Some(L + at / 588), Some(V + at % 588 / 28), tail];
        out.extend(jamo.into_iter().flatten().filter_map(char::from_u32).map(|c| (c, 0)));
    } else if let Some((first, second)) = t.parts.get(&c) {
        decompose(t, *first, out);
        second.iter().for_each(|c| decompose(t, *c, out));
    } else {
        let at = t.ranges.partition_point(|(_, to, _)| *to < c);
        out.push((c, t.ranges.get(at).filter(|(from, ..)| *from <= c).map_or(0, |(.., class)| *class)));
    }
}
fn compose(t: &Tables, a: char, b: char) -> Option<char> {
    let (x, y) = (a as u32, b as u32);
    if (L..L + 19).contains(&x) && (V..V + 21).contains(&y) {
        char::from_u32(S + ((x - L) * 21 + y - V) * 28)
    } else if (S..S + 11172).contains(&x) && (x - S) % 28 == 0 && (T + 1..T + 28).contains(&y) {
        char::from_u32(x + y - T)
    } else {
        t.whole.get(&(a, b)).copied()
    }
}

pub fn nfc(text: &str) -> Cow<'_, str> {
    // Nothing before the first combining character can change.
    if text.chars().all(|c| c < '\u{300}') {
        return Cow::Borrowed(text);
    }
    let t = tables();
    let mut all = Vec::new();
    text.chars().for_each(|c| decompose(t, c, &mut all));
    for marks in all.split_mut(|(_, class)| *class == 0) {
        marks.sort_by_key(|(_, class)| *class);
    }
    let mut out: Vec<char> = Vec::with_capacity(all.len());
    // The last character that others can join, and the class of what stands after it.
    let (mut base, mut last) = (None, None);
    for (c, class) in all {
        let near = last.is_none_or(|last| last < class);
        if let Some((at, joined)) = base.filter(|_| near).and_then(|at: usize| Some((at, compose(t, out[at], c)?))) {
            out[at] = joined;
            continue;
        }
        if class == 0 {
            (base, last) = (Some(out.len()), None);
        } else {
            last = Some(class);
        }
        out.push(c);
    }
    Cow::Owned(out.into_iter().collect())
}
