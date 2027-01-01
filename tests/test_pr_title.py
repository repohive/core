from repohive_github.writer import GITHUB_TITLE_LIMIT, pr_title


def test_pr_title_is_bounded_to_github_limit():
    summary = (
        "Refactored the build to emit a tiny bookmarklet loader (<2000 chars), output both a "
        "loader ('dist/bookmarklet.txt') and a full bundle ('dist/tile-tangle-bot.bundle.js'), "
        "and updated README and tests accordingly. Loader now injects via CDN, avoids double "
        "injection, and all acceptance/test criteria are met."
    )
    assert len(summary) == 306
    title = pr_title(summary)
    assert len(title) <= GITHUB_TITLE_LIMIT
    assert title.endswith("…")
    assert summary.startswith(title[:-1])


def test_pr_title_keeps_short_titles_and_uses_first_line():
    assert pr_title("Fix bookmarklet size") == "Fix bookmarklet size"
    assert pr_title("\n\nFirst line\nSecond line") == "First line"
    assert pr_title("   ") == "RepoHive changes"
