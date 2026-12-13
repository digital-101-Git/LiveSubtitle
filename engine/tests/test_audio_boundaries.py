import pytest

from engine.audio import forced_overlap_candidate, remove_forced_overlap, remove_overlap, seam_repetition


@pytest.mark.parametrize('previous,current,expected', [
    ('他说这是一个测试。', '一个，测试已经完成。', '已经完成。'),
    ('結果をもう一度確認します。', '確認します、続けてください。', '続けてください。'),
    ('今天的天气很好。', '天气很好，我们出发吧。', '我们出发吧。'),
    ('今天的天气很好。', '天气很好。', '天气很好。'),
    ('你听我说。', '你听我说完再回答。', '你听我说完再回答。'),
    ('等等。你听我说。', '你听我说完再回答。', '你听我说完再回答。'),
    ('他一直哈哈哈哈', '哈哈哈哈然后走了', '哈哈哈哈然后走了'),
    ('hello beautiful world', 'beautiful world again', 'again'),
    ('a contest', 'test again', 'test again'),
    ('test', 'testing', 'testing'),
    ('hello', 'hello again', 'hello again'),
    ('他很喜欢这里。', '这里确实不错。', '这里确实不错。'),
    ('不要再欺负的？', '欺负的结果很严重。', '欺负的结果很严重。'),
])
def test_normalized_overlap_preserves_short_and_actual_repetition(previous, current, expected):
    assert remove_forced_overlap(previous, current, 'zh') == expected


@pytest.mark.parametrize('previous,current', [
    ('금액은 1000', '1000.5원입니다.'),
    ('It was 1,000', '1,000,000 won.'),
    ('The date is 2026', '2026-12-12.'),
    ('The date is 2026', '2026/12/08.'),
    ('Start at 10:15', '10:15:45 UTC.'),
    ('The range is 1000', '1000–2000.'),
    ('The cost is 1000', '1000\u202f000 euros.'),
    ('The amount is １２３４', '１２３４．５元。'),
    ('지난해 대한민국', '대한민국에서는 이렇습니다.'),
    ('이번은 시험입니다', '시험입니다만 다음은 다릅니다.'),
    ('I didn', 'didn’t go.'),
    ('He is well', 'well-known here.'),
    ('This is a café', 'caféine is bitter.'),
    ('This is a cafe', 'cafe\u0301 is open.'),
    ('Repeat code word code', 'code word codex.'),
    # The previous suffix can also start in the middle of a token.
    ('See 12/2026', '2026 more.'),
    ('It cost 1,000,000', '000,000 won.'),
    ('It is well-known', 'known here.'),
    ('이곳은대한민국', '대한민국 사람입니다.'),
])
def test_literal_overlap_preserves_incomplete_words_and_numbers(previous, current):
    assert remove_forced_overlap(previous, current) == current
    assert remove_overlap(previous, current) == current


@pytest.mark.parametrize('previous,current,expected', [
    ('It was 1000', '1000, then 2000.', 'then 2000.'),
    ('It was 1000.5', '1000.5 dollars.', 'dollars.'),
    ('The date is 2026/12/08', '2026/12/08 again.', 'again.'),
    ('The morning train', 'TRAIN arrives.', 'arrives.'),
    ('A well-known', 'well-known name.', 'name.'),
    ('Welcome to the café', 'café, enjoy.', 'enjoy.'),
    ('지난해 대한민국', '대한민국 대표단입니다.', '대표단입니다.'),
    ('今天的天气很好', '天气很好，我们出发吧。', '我们出发吧。'),
    ('結果をもう一度確認します', '確認します。続けてください。', '続けてください。'),
])
def test_literal_overlap_still_removes_complete_units(previous, current, expected):
    assert remove_forced_overlap(previous, current) == expected
    assert remove_overlap(previous, current) == expected


def test_chinese_script_comparison_preserves_original_remaining_text(monkeypatch):
    from engine import text_normalization
    monkeypatch.setattr(text_normalization, 'chinese_comparison_text',
                        lambda text: text.translate(str.maketrans({'測':'测', '試':'试', '經':'经', '結':'结', '束':'束'})))
    assert remove_forced_overlap('這是一個測試結果。', '測试结果，已經結束。', 'zh') == '已經結束。'


@pytest.mark.parametrize('seam,decision', [
    ('提醒你听我说完再回答。', 'single'),
    ('提醒你听我说，听我说完再回答。', 'repeated'),
    ('听我说完再回答。', 'ambiguous'),
    ('提醒你说完再回答。', 'ambiguous'),
    ('提醒你听我说完再回答。提醒你听我说完再回答。', 'ambiguous'),
    ('提醒你听我说完再回答。提醒你听我说听我说完再回答。', 'ambiguous'),
    ('', 'ambiguous'),
])
def test_short_overlap_requires_unique_audio_observation_and_retains_actual_repeat(seam, decision):
    match = forced_overlap_candidate('提醒你听我说。', '听我说完再回答。', 'zh')
    assert match.key == '听我说'
    assert seam_repetition(match, seam, 'zh') == decision
    # Candidate detection alone must never remove these three characters.
    assert remove_forced_overlap('提醒你听我说。', '听我说完再回答。', 'zh') == '听我说完再回答。'


def test_no_candidate_when_no_novel_suffix_or_one_character_or_latin_product():
    assert forced_overlap_candidate('他说不。', '不要走。', 'zh') is None
    assert forced_overlap_candidate('听我说。', '听我说。', 'zh') is None
    assert forced_overlap_candidate('HDTV。', 'TV更新了。', 'zh') is None


def test_homophone_names_are_never_equalized():
    assert forced_overlap_candidate('他叫白小棠。', '白小糖已经来了。', 'zh') is None
