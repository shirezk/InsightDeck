from xhs_insight.pipeline.anonymize import (
    content_hash,
    hash_author,
    mask_pii,
    normalize_text,
    sanitize_url,
    stable_id,
)


def test_mask_pii_removes_contacts_and_links() -> None:
    text = (
        "电话 13812345678，加微信：wxid_abc123，邮箱 someone@example.com，"
        "身份证 110105199001011234，链接 https://www.xiaohongshu.com/explore/abc?xsec_token=secret "
        "记得 @小明同学 看一下"
    )
    masked = mask_pii(text)
    for token in ("13812345678", "wxid_abc123", "someone@example.com", "110105199001011234", "xsec_token", "@小明同学"):
        assert token not in masked
    assert "[联系方式已移除]" in masked
    assert "[证件号已移除]" in masked
    assert "[链接已移除]" in masked
    assert "[用户A]" in masked
    # 幂等
    assert mask_pii(masked) == masked


def test_mask_pii_keeps_meaningful_text() -> None:
    text = "带狗坐高铁不让进车厢，托运报价从三百到一千二都有。"
    assert mask_pii(text) == text


def test_sanitize_url_strips_token_and_fragment() -> None:
    url = sanitize_url("https://www.xiaohongshu.com/explore/abc123?xsec_token=secret#comment")
    assert url == "https://www.xiaohongshu.com/explore/abc123"
    assert sanitize_url("not a url") is None
    assert sanitize_url(None) is None
    assert sanitize_url("") is None


def test_hash_author_deterministic_and_salted() -> None:
    first = hash_author("  小猫 妈妈 ", "salt-a")
    second = hash_author("小猫 妈妈", "salt-a")
    third = hash_author("小猫 妈妈", "salt-b")
    assert first == second
    assert first != third
    assert first is not None and len(first) == 64
    assert hash_author("   ", "salt-a") is None


def test_normalize_text_and_hashes() -> None:
    assert normalize_text(" Hello  World，你好 ") == "helloworld,你好"
    assert content_hash("A  B") == content_hash("ab")
    assert stable_id("note", "a", "b") == stable_id("note", "a", "b")
    assert stable_id("note", "a", "b") != stable_id("note", "b", "a")
