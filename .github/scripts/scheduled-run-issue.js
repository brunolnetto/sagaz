// Tracks failed scheduled runs in one issue per workflow (#893).
//
// Called by .github/workflows/scheduled-runs.yml through actions/github-script when a watched
// workflow completes. Only scheduled runs count:
// - a failed run opens the issue "ci: scheduled <workflow> failed on <branch>", labelled ci,
//   or comments on it when it is already open;
// - a successful run comments on that issue and closes it;
// - any other run (cancelled, skipped, not scheduled) changes nothing.

const FAILED = new Set(['failure', 'timed_out', 'startup_failure']);
const LABEL = 'ci';

function issueTitle(run) {
  return `ci: scheduled ${run.name} failed on ${run.head_branch}`;
}

function runLine(run) {
  const when = run.run_started_at || run.created_at;
  return `[${run.name} #${run.run_number}](${run.html_url}) (${run.head_sha.slice(0, 7)}, ${when})`;
}

async function findOpenIssue(github, owner, repo, title) {
  const issues = await github.paginate(github.rest.issues.listForRepo, {
    owner,
    repo,
    state: 'open',
    labels: LABEL,
    per_page: 100,
  });
  return issues.find((issue) => !issue.pull_request && issue.title === title);
}

module.exports = async ({ github, context, core }) => {
  const run = context.payload.workflow_run;
  if (!run || run.event !== 'schedule') {
    core.info('Not a scheduled run: nothing to do.');
    return 'ignored';
  }
  const failed = FAILED.has(run.conclusion);
  if (!failed && run.conclusion !== 'success') {
    core.info(`Scheduled run concluded "${run.conclusion}": nothing to do.`);
    return 'ignored';
  }

  const { owner, repo } = context.repo;
  const title = issueTitle(run);
  const issue = await findOpenIssue(github, owner, repo, title);

  if (failed) {
    const line = `The scheduled run ${runLine(run)} concluded \`${run.conclusion}\`.`;
    if (issue) {
      await github.rest.issues.createComment({ owner, repo, issue_number: issue.number, body: line });
      core.info(`Commented on #${issue.number}.`);
      return 'commented';
    }
    const body = [
      line,
      '',
      'This issue is updated by every failed scheduled run of the workflow, and closed by the',
      'next successful one (`.github/workflows/scheduled-runs.yml`).',
    ].join('\n');
    const created = await github.rest.issues.create({ owner, repo, title, body, labels: [LABEL] });
    core.info(`Opened #${created.data.number}.`);
    return 'opened';
  }

  if (!issue) {
    core.info('Scheduled run succeeded and no issue is open.');
    return 'ignored';
  }
  await github.rest.issues.createComment({
    owner,
    repo,
    issue_number: issue.number,
    body: `The scheduled run ${runLine(run)} succeeded: closing.`,
  });
  await github.rest.issues.update({
    owner,
    repo,
    issue_number: issue.number,
    state: 'closed',
    state_reason: 'completed',
  });
  core.info(`Closed #${issue.number}.`);
  return 'closed';
};

module.exports.issueTitle = issueTitle;
