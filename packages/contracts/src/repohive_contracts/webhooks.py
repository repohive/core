from __future__ import annotations

from pydantic import BaseModel, Field


# GitHub can add fields without versioning webhook events.
class Actor(BaseModel):
    id: int
    login: str
    type: str


class InstallationRef(BaseModel):
    id: int


class InstallationDetails(InstallationRef):
    account: Actor
    permissions: dict[str, str]


class RepositoryRef(BaseModel):
    id: int
    full_name: str
    private: bool


class HookRepository(RepositoryRef):
    default_branch: str
    fork: bool = False


class Label(BaseModel):
    name: str


class Issue(BaseModel):
    pull_request: dict | None = None
    number: int
    user: Actor
    title: str
    body: str | None = None
    author_association: str
    labels: list[Label] = Field(default_factory=list)


class Branch(BaseModel):
    sha: str
    ref: str
    repo: HookRepository | None = None


class PullRequest(Issue):
    base: Branch
    head: Branch
    draft: bool = False


class Comment(BaseModel):
    id: int
    user: Actor
    body: str | None
    author_association: str


class Event[T: InstallationRef](BaseModel):
    sender: Actor
    installation: T


class RepositoryEvent(Event[InstallationRef]):
    repository: HookRepository


class IssuesPayload(RepositoryEvent):
    action: str
    issue: Issue
    label: Label | None = None


class IssueCommentPayload(IssuesPayload):
    comment: Comment


class PullRequestPayload(RepositoryEvent):
    action: str
    number: int
    pull_request: PullRequest
    label: Label | None = None


class Review(Comment):
    state: str
    commit_id: str


class PullRequestReviewPayload(PullRequestPayload):
    review: Review


class PushPayload(RepositoryEvent):
    ref: str
    before: str
    after: str
    deleted: bool
    forced: bool


class InstallationPayload(Event[InstallationDetails]):
    action: str
    repositories: list[RepositoryRef] = Field(default_factory=list)


class InstallationRepositoriesPayload(Event[InstallationDetails]):
    action: str
    repositories_added: list[RepositoryRef]
    repositories_removed: list[RepositoryRef]


WEBHOOK_MODELS = {
    "issues": IssuesPayload,
    "issue_comment": IssueCommentPayload,
    "pull_request": PullRequestPayload,
    "pull_request_review": PullRequestReviewPayload,
    "push": PushPayload,
    "installation": InstallationPayload,
    "installation_repositories": InstallationRepositoriesPayload,
}
