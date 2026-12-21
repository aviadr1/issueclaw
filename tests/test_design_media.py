"""The report must account for handoffs, not silently lose their visuals."""

import json
from unittest.mock import patch

import pytest

from issueclaw import design_media
from issueclaw.design_media import (
    discover_routes,
    select_previews,
    select_states,
    validate_report,
)


def pull_request(number, day, named, others=()):
    url = f"https://preview.example.test/pr-{number}/"
    return {
        "url": f"https://github.com/acme/app/pull/{number}",
        "commits": [{"committedDate": f"2026-12-{day:02}T09:00:00Z"}],
        "routes": [url + path for path in (*others, *named)],
        "named_routes": [url + path for path in named],
    }


def chosen(prs, limit):
    return {route.split("test/")[1] for _, route in select_previews(prs, limit)}


def test_previews_beyond_the_limit_are_left_out_and_never_an_error():
    prs = [pull_request(n, n, ["demo"], ["dev/a", "dev/b"]) for n in range(1, 24)]
    assert len(select_previews(prs, 40)) == 40
    assert len(select_previews(prs, 100)) == 69
    assert select_previews([], 40) == set()


def test_a_named_preview_of_old_work_comes_before_a_repeated_page_of_new_work():
    old = pull_request(1, 1, ["demo"])
    new = pull_request(2, 20, ["demo"], ["dev/inherited"])
    assert chosen([old, new], 2) == {"pr-1/demo", "pr-2/demo"}
    assert chosen([old, new], 3) == {"pr-1/demo", "pr-2/demo", "pr-2/dev/inherited"}


def test_among_equal_previews_the_newest_work_comes_first():
    prs = [pull_request(n, n, ["demo"]) for n in (3, 9, 5)]
    assert chosen(prs, 2) == {"pr-9/demo", "pr-5/demo"}


def test_every_pull_request_gets_a_preview_before_any_gets_a_repeated_page():
    unnamed = pull_request(1, 1, [], ["dev/a", "dev/b"])
    new = pull_request(2, 20, ["demo"], ["dev/a", "dev/b"])
    assert chosen([new, unnamed], 2) == {"pr-2/demo", "pr-1/dev/a"}


def test_the_previews_a_pull_request_names_are_told_apart_from_its_changed_files():
    base = "https://preview.example.test/pr-7"

    def github(*args):
        path = args[-1] if args[1] != "--method" else args[3]
        if path == "search/issues":
            return [
                {
                    "incomplete_results": False,
                    "total_count": 1,
                    "items": [{"number": 7}],
                }
            ]
        if "/files" in path:
            return [
                [
                    {"filename": f"src/routes/dev.{page}.tsx", "status": "added"}
                    for page in ("named", "inherited")
                ]
            ]
        return {
            "body": f"Open {base}/dev/named",
            "changed_files": 2,
            "html_url": "https://github.com/acme/app/pull/7",
            "title": "Prototype",
            "head": {"sha": "head"},
        }

    config = {
        "repositories": ["acme/app"],
        "design_authors": ["designer"],
        "preview_hosts": ["preview.example.test"],
        "routes": {"acme/app#7": ["/configured"]},
    }
    with (
        patch.object(design_media, "gh_json", side_effect=github),
        patch.object(
            design_media, "compact_discussions", return_value={"comments": []}
        ),
        patch.object(design_media, "commits", return_value=[]),
    ):
        [pr] = design_media.inventory(config)
    assert pr["routes"] == [
        f"{base}/configured",
        f"{base}/dev/inherited",
        f"{base}/dev/named",
    ]
    assert pr["named_routes"] == [f"{base}/configured", f"{base}/dev/named"]


def test_a_pull_request_without_commits_is_still_considered():
    bare = {"url": "https://github.com/acme/app/pull/7", "routes": ["https://p/x"]}
    assert select_previews([bare], 1) == {(bare["url"], "https://p/x")}


def test_routes_use_exact_static_entry_and_changed_dev_routes():
    routes = discover_routes(
        "https://preview.example.test/pr-42/",
        "Open https://preview.example.test/pr-42/mobile-demo/index.html; source is `apps/app/public/mobile-demo/index.html`.",
        [
            "apps/app/public/mobile-demo/index.html",
            "apps/app/src/routes/_app/dev.showcase.tsx",
        ],
    )
    assert set(routes) == {
        "https://preview.example.test/pr-42/mobile-demo/index.html",
        "https://preview.example.test/pr-42/dev/showcase",
    }


def test_state_selection_preserves_description_only_inventory_without_capturing_it():
    states = [
        {"label": "01 Default", "described_only": False},
        {"label": "02 Checkout DESC", "described_only": True},
        {"label": "03 Empty shelf", "described_only": False},
        {"label": "04 Join failed", "described_only": False},
    ]
    assert [s["label"] for s in select_states(states, 3)] == [
        "01 Default",
        "03 Empty shelf",
        "04 Join failed",
    ]


def test_report_cannot_omit_captured_pr_or_embed_unpublished_media(tmp_path):
    manifest = {
        "prs": [{"url": "https://github.com/acme/app/pull/42"}],
        "captures": [
            {
                "id": "42-feed",
                "pr_url": "https://github.com/acme/app/pull/42",
                "file": "feed.png",
                "sha256": "abc",
            }
        ],
    }
    plan = {
        "sources": [{"pr_url": manifest["prs"][0]["url"], "media_ids": ["42-feed"]}]
    }
    with pytest.raises(ValueError, match="hosted"):
        validate_report(manifest, plan, "![Feed](file.png)")
    manifest["captures"][0]["hosted_url"] = "https://media.example.test/feed.png"
    with pytest.raises(ValueError, match="embedded"):
        validate_report(manifest, plan, "A report without images")
    with pytest.raises(ValueError, match="accounted"):
        validate_report(manifest, {"sources": []}, "A report without coverage")
    validate_report(manifest, plan, "![Feed](https://media.example.test/feed.png)")
    with pytest.raises(ValueError, match="embedded"):
        validate_report(manifest, plan, "[Feed](https://media.example.test/feed.png)")
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))


def test_exclusion_needs_visible_reason_and_unknown_media_is_rejected():
    url = "https://github.com/acme/app/pull/42"
    manifest = {"prs": [{"url": url}], "captures": []}
    plan = {
        "sources": [
            {"pr_url": url, "exclusion_reason": "Preview requires authentication"}
        ]
    }
    with pytest.raises(ValueError, match="visible"):
        validate_report(manifest, plan, "Everything is covered")
    validate_report(manifest, plan, f"[{url}]({url}): Preview requires authentication")
    with pytest.raises(ValueError, match="unknown"):
        validate_report(
            manifest, {"sources": [{"pr_url": url, "media_ids": ["fake"]}]}, ""
        )


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_gallery_requires_three_distinct_images_or_visible_limitation(count):
    pr = "https://github.com/acme/app/pull/42"
    captures = [
        dict(
            id=f"s{i}",
            pr_url=pr,
            kind="prototype",
            state_url=f"https://preview.example.test/pr-42/#/s{i}",
            hosted_url=f"https://media.example.test/s{i}.png",
        )
        for i in range(4)
    ]
    manifest = dict(prs=[dict(url=pr)], captures=captures)
    source = dict(pr_url=pr, media_ids=[c["id"] for c in captures[:count]])
    report = f"[Source PR]({pr})\n" + "\n".join(
        f"![State]({c['hosted_url']}) [Explore state]({c['state_url']})"
        for c in captures[:count]
    )
    if count < 3:
        with pytest.raises(ValueError, match="Three distinct"):
            validate_report(manifest, dict(sources=[source]), report)
        source["visual_limitation"] = (
            "Only these states show the feature; other captures are inherited fixtures."
        )
        report += "\n" + source["visual_limitation"]
    validate_report(manifest, dict(sources=[source]), report)
    with pytest.raises(ValueError, match="prototype link"):
        validate_report(
            manifest,
            dict(sources=[source]),
            report.replace(
                "https://preview.example.test/", "https://wrong.example.test/"
            ),
        )


def test_every_embedded_image_is_one_that_publishing_can_upload():
    url = "https://media.example.test/feed.png"
    pr = "https://github.com/acme/web/pull/1"
    capture = {"id": "feed", "pr_url": pr, "hosted_url": url}
    manifest = {"prs": [{"url": pr}], "captures": [capture]}
    plan = {"sources": [{"pr_url": pr, "media_ids": ["feed"]}]}

    slack = "![Old](https://files.slack.com/old.png)"
    validate_report(manifest, plan, f"![Feed]({url})\n\n{slack}")
    with pytest.raises(ValueError, match="not a captured one"):
        validate_report(
            manifest,
            plan,
            f"![Feed]({url})\n\n![Other](https://example.test/other.png)",
        )
