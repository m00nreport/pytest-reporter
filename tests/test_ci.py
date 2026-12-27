import pytest

from m00n_reporter.ci import detect_ci_attributes


def test_no_ci_returns_empty():
    assert detect_ci_attributes({}) == {}


def test_github_actions_mapping():
    attrs = detect_ci_attributes({
        "GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW": "CI",
        "GITHUB_RUN_NUMBER": "42", "GITHUB_SHA": "abc123",
        "GITHUB_REF_NAME": "main", "GITHUB_EVENT_NAME": "push",
        "GITHUB_ACTOR": "octocat", "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "org/repo", "GITHUB_RUN_ID": "777",
    })
    assert attrs == {
        "pipeline": "CI", "build_number": "42", "commit": "abc123",
        "branch": "main", "trigger": "push", "triggered_by": "octocat",
        "build_url": "https://github.com/org/repo/actions/runs/777",
    }


def test_github_ref_fallback_strips_refs_heads():
    attrs = detect_ci_attributes({"GITHUB_ACTIONS": "true",
                                  "GITHUB_REF": "refs/heads/feature/x"})
    assert attrs["branch"] == "feature/x"


@pytest.mark.parametrize("env", [
    {"GITHUB_ACTIONS": "true", "GITHUB_REF_NAME": "12/merge", "GITHUB_REF": "refs/pull/12/merge",
     "GITHUB_HEAD_REF": "feature/x"},
    {"TF_BUILD": "True", "BUILD_SOURCEBRANCH": "refs/pull/12/merge",
     "SYSTEM_PULLREQUEST_SOURCEBRANCH": "refs/heads/feature/x"},
    {"JENKINS_URL": "http://ci", "BRANCH_NAME": "PR-12", "CHANGE_BRANCH": "feature/x"},
    {"TRAVIS": "true", "TRAVIS_BRANCH": "main", "TRAVIS_PULL_REQUEST_BRANCH": "feature/x"},
], ids=["github", "azure", "jenkins", "travis"])
def test_a_pull_request_is_filed_under_its_own_branch(env):
    assert detect_ci_attributes(env)["branch"] == "feature/x"


@pytest.mark.parametrize("env", [
    {"GITHUB_ACTIONS": "true", "GITHUB_REF_NAME": "main", "GITHUB_HEAD_REF": ""},
    {"TF_BUILD": "True", "BUILD_SOURCEBRANCH": "refs/heads/main"},
    {"JENKINS_URL": "http://ci", "BRANCH_NAME": "main"},
    {"JENKINS_URL": "http://ci", "GIT_BRANCH": "main"},
    {"TRAVIS": "true", "TRAVIS_BRANCH": "main", "TRAVIS_PULL_REQUEST_BRANCH": ""},
], ids=["github", "azure", "jenkins", "jenkins-plain", "travis"])
def test_a_push_keeps_its_branch(env):
    assert detect_ci_attributes(env)["branch"] == "main"


def test_first_match_wins_github_over_gitlab():
    attrs = detect_ci_attributes({"GITHUB_ACTIONS": "true", "GITLAB_CI": "true",
                                  "CI_COMMIT_SHA": "zzz"})
    assert "commit" not in attrs or attrs.get("commit") != "zzz"


def test_gitlab_mapping():
    attrs = detect_ci_attributes({
        "GITLAB_CI": "true", "CI_PIPELINE_NAME": "pipe", "CI_PIPELINE_ID": "9",
        "CI_PIPELINE_URL": "https://gl/p/9", "CI_PIPELINE_SOURCE": "push",
        "CI_COMMIT_SHA": "def", "CI_COMMIT_REF_NAME": "dev",
        "CI_JOB_URL": "https://gl/j/1", "CI_GITLAB_USER_LOGIN": "me",
    })
    assert attrs["build_number"] == "9" and attrs["ci_job_url"] == "https://gl/j/1"


def test_jenkins_azure_bitbucket_circle_travis_triggers():
    assert "build_number" in detect_ci_attributes(
        {"JENKINS_URL": "http://j", "BUILD_NUMBER": "1", "JOB_NAME": "job"})
    assert "build_number" in detect_ci_attributes(
        {"TF_BUILD": "True", "BUILD_BUILDNUMBER": "2",
         "BUILD_SOURCEBRANCH": "refs/heads/main"})
    assert detect_ci_attributes(
        {"TF_BUILD": "True", "BUILD_SOURCEBRANCH": "refs/heads/main"})["branch"] == "main"
    assert "build_url" in detect_ci_attributes(
        {"BITBUCKET_PIPELINE_UUID": "u", "BITBUCKET_BUILD_NUMBER": "3",
         "BITBUCKET_WORKSPACE": "w", "BITBUCKET_REPO_SLUG": "r"})
    assert "commit" in detect_ci_attributes({"CIRCLECI": "true", "CIRCLE_SHA1": "s"})
    assert "commit" in detect_ci_attributes({"TRAVIS": "true", "TRAVIS_COMMIT": "t"})
