from job_alert_bot.filtering import Experience, Stack, Title, cheap_filters, content_filters


def t(title, **kw):
    return {"title": title, "location": "Mumbai, Maharashtra, India", **kw}


def test_title_blocks_senior_and_level_markers():
    for title in [
        "Senior Python Developer", "Sr. Software Engineer", "Sr Backend Engineer", "Lead Full Stack Developer",
        "Principal Engineer", "Staff Software Engineer", "Engineering Manager", "Solutions Architect",
        "Software Engineer II", "SDE-3", "SDE III", "Developer 3", "Python Developer Intern",
        "Software Engineering Internship", "Trainee Software Developer", "Head of Engineering",
    ]:
        assert Title.passes(t(title))[0] is False, title


def test_title_allows_normal_roles():
    for title in [
        "Python Developer", "Full Stack Developer", "SDE 1", "Software Engineer I", "Backend Developer",
        "Associate Forward Deployed Engineer (Claude & Full-Stack AI) - Mumbai - 0-3Yrs",
        "GenAI Developer", "Software Engineer", "AI Engineer",
    ]:
        assert Title.passes(t(title))[0] is True, title


def test_title_is_word_based_not_substring():
    assert Title.passes(t("Leaderboard Engineer"))[0] is True   # not 'lead'
    assert Title.passes(t("Headless CMS Developer"))[0] is True  # not 'head'


def test_stack_java_does_not_match_javascript():
    row = t("Frontend Dev", description="We use JavaScript and CSS only. " * 20)
    ok, reason = Stack.passes(row)
    hits = Stack.matched_keywords(row)
    assert "java" not in hits and "javascript" in hits


def test_stack_missing_description_is_not_a_rejection():
    ok, reason = Stack.passes(t("Associate Forward Deployed Engineer (Claude & Full-Stack AI)"))
    assert ok and "description unavailable" in reason


def test_stack_with_real_description_but_no_keywords_is_rejected():
    ok, _ = Stack.passes(t("Software Developer", description="We build things in COBOL and Fortran. " * 20))
    assert not ok


def test_stack_excludes_dotnet():
    ok, reason = Stack.passes(t("Developer", description=".NET Developer with Python knowledge " * 10))
    assert not ok and "excluded" in reason


def test_experience_cases():
    cases = [
        ("Experience: 5\u20138 years in backend development", 5),
        ("Minimum five years of experience in FastAPI", 5),
        ("We need 3 to 5 years of experience", 3),
        ("Fresher or 0-1 year experience", 0),
        ("at least 6 yrs experience", 6),
        ("Founded 10 years ago, our team has 1 year of runway left", None),
        ("Over the last 3 years we grew; experience is a plus", None),
        ("Looking for a seasoned engineer", None),
    ]
    for text, expected in cases:
        assert Experience.extract_min_years(text) == expected, text


def test_experience_in_title():
    ok, note = Experience.passes({"title": "Software Engineer - Mumbai - 4-6 Yrs", "description": ""})
    assert not ok
    ok, note = Experience.passes({"title": "Engineer - Mumbai - 0-3Yrs", "description": ""})
    assert ok


def test_experience_limit_from_config():
    from job_alert_bot.utils import Configuration
    assert Configuration.MAX_EXPERIENCE_YEARS == 2
    assert Experience.passes({"title": "x", "description": "2-4 years of experience"})[0] is True
    assert Experience.passes({"title": "x", "description": "3-5 years of experience"})[0] is False


def test_cheap_and_content_split():
    assert cheap_filters(t("Python Developer"))[0] is True
    assert cheap_filters({"title": "Python Developer", "location": "Pune, India"})[0] is False
    ok, _, note = content_filters(t("Python Developer", description="Python and FastAPI, 1-2 years of experience. " * 8))
    assert ok and "1" in note
