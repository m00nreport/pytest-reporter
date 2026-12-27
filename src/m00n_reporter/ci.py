"""CI environment detection. Parity with the JS reporter's detectCIAttributes:
same providers, same trigger vars, same attribute keys, first match wins.
Only non-empty values are included."""


def _put(attrs, key, value):
    if value:
        attrs[key] = value


def detect_ci_attributes(env):
    attrs = {}
    if env.get("GITHUB_ACTIONS"):
        _put(attrs, "pipeline", env.get("GITHUB_WORKFLOW"))
        _put(attrs, "build_number", env.get("GITHUB_RUN_NUMBER"))
        _put(attrs, "commit", env.get("GITHUB_SHA"))
        # A pull request is built from "12/merge"; its own branch is the head.
        branch = env.get("GITHUB_HEAD_REF") or env.get("GITHUB_REF_NAME")
        if not branch and env.get("GITHUB_REF"):
            branch = env["GITHUB_REF"].replace("refs/heads/", "")
        _put(attrs, "branch", branch)
        _put(attrs, "trigger", env.get("GITHUB_EVENT_NAME"))
        _put(attrs, "triggered_by", env.get("GITHUB_ACTOR"))
        if env.get("GITHUB_SERVER_URL") and env.get("GITHUB_REPOSITORY") and env.get("GITHUB_RUN_ID"):
            _put(attrs, "build_url",
                 f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}")
    elif env.get("GITLAB_CI"):
        _put(attrs, "pipeline", env.get("CI_PIPELINE_NAME"))
        _put(attrs, "build_number", env.get("CI_PIPELINE_ID"))
        _put(attrs, "build_url", env.get("CI_PIPELINE_URL"))
        _put(attrs, "trigger", env.get("CI_PIPELINE_SOURCE"))
        _put(attrs, "commit", env.get("CI_COMMIT_SHA"))
        _put(attrs, "branch", env.get("CI_COMMIT_REF_NAME"))
        _put(attrs, "ci_job_url", env.get("CI_JOB_URL"))
        _put(attrs, "triggered_by", env.get("CI_GITLAB_USER_LOGIN"))
    elif env.get("JENKINS_URL"):
        _put(attrs, "pipeline", env.get("JOB_NAME"))
        _put(attrs, "build_number", env.get("BUILD_NUMBER"))
        _put(attrs, "build_url", env.get("BUILD_URL"))
        _put(attrs, "commit", env.get("GIT_COMMIT"))
        # BRANCH_NAME of a pull request is "PR-12".
        _put(attrs, "branch", env.get("CHANGE_BRANCH") or env.get("BRANCH_NAME")
             or env.get("GIT_BRANCH"))
    elif env.get("BITBUCKET_PIPELINE_UUID"):
        _put(attrs, "build_number", env.get("BITBUCKET_BUILD_NUMBER"))
        _put(attrs, "commit", env.get("BITBUCKET_COMMIT"))
        _put(attrs, "branch", env.get("BITBUCKET_BRANCH"))
        if env.get("BITBUCKET_WORKSPACE") and env.get("BITBUCKET_REPO_SLUG") and env.get("BITBUCKET_BUILD_NUMBER"):
            _put(attrs, "build_url",
                 f"https://bitbucket.org/{env['BITBUCKET_WORKSPACE']}/{env['BITBUCKET_REPO_SLUG']}"
                 f"/pipelines/results/{env['BITBUCKET_BUILD_NUMBER']}")
    elif env.get("TF_BUILD"):
        _put(attrs, "pipeline", env.get("BUILD_DEFINITIONNAME"))
        _put(attrs, "build_number", env.get("BUILD_BUILDNUMBER"))
        _put(attrs, "commit", env.get("BUILD_SOURCEVERSION"))
        branch = env.get("SYSTEM_PULLREQUEST_SOURCEBRANCH") or env.get("BUILD_SOURCEBRANCH")
        _put(attrs, "branch", branch.replace("refs/heads/", "") if branch else None)
        _put(attrs, "trigger", env.get("BUILD_REASON"))
        if env.get("SYSTEM_TEAMFOUNDATIONSERVERURI") and env.get("SYSTEM_TEAMPROJECT") and env.get("BUILD_BUILDID"):
            _put(attrs, "build_url",
                 f"{env['SYSTEM_TEAMFOUNDATIONSERVERURI']}{env['SYSTEM_TEAMPROJECT']}"
                 f"/_build/results?buildId={env['BUILD_BUILDID']}")
    elif env.get("CIRCLECI"):
        _put(attrs, "pipeline", env.get("CIRCLE_WORKFLOW_JOB_NAME"))
        _put(attrs, "build_number", env.get("CIRCLE_BUILD_NUM"))
        _put(attrs, "build_url", env.get("CIRCLE_BUILD_URL"))
        _put(attrs, "commit", env.get("CIRCLE_SHA1"))
        _put(attrs, "branch", env.get("CIRCLE_BRANCH"))
        _put(attrs, "triggered_by", env.get("CIRCLE_USERNAME"))
    elif env.get("TRAVIS"):
        _put(attrs, "build_number", env.get("TRAVIS_BUILD_NUMBER"))
        _put(attrs, "build_url", env.get("TRAVIS_BUILD_WEB_URL"))
        _put(attrs, "commit", env.get("TRAVIS_COMMIT"))
        # TRAVIS_BRANCH of a pull request is the branch it goes into.
        _put(attrs, "branch", env.get("TRAVIS_PULL_REQUEST_BRANCH") or env.get("TRAVIS_BRANCH"))
        _put(attrs, "trigger", env.get("TRAVIS_EVENT_TYPE"))
    return attrs
