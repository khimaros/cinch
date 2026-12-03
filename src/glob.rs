//! component-level glob matching for perms rules.

/// match a single path component against a pattern with `*` and `?`.
pub fn match_component(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut pi, mut ti) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;

    while ti < t.len() {
        if pi < p.len() && (p[pi] == '?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star_pi = Some(pi);
            star_ti = ti;
            pi += 1;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }

    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

/// return true when rule_parts matches path_parts or an ancestor of it.
pub fn rule_matches(rule_parts: &[String], path_parts: &[&str]) -> bool {
    if path_parts.len() < rule_parts.len() {
        return false;
    }
    rule_parts
        .iter()
        .zip(path_parts.iter())
        .all(|(pat, seg)| match_component(pat, seg))
}
