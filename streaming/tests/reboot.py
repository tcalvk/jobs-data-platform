"""Disposable local migration, repeated HA recovery and metadata loss test."""
import argparse
import json
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from smoke import (COMPOSE, Stack, SERVICES, fixture_batches, fixture_counts, input_id,
                   require, positive_seconds)


class RebootStack(Stack):
    services = (*SERVICES, 'zk')

    def configure(self):
        self.manual = self.compose_args
        self.ha = self.manual + ('-f', str(COMPOSE.with_name('compose.ha.yaml')))
        self.migrate = self.ha + ('-f', str(COMPOSE.with_name('compose.migrate.yaml')))
        self.rollback = self.manual + ('-f', str(COMPOSE.with_name('compose.rollback.yaml')))
        self.env['FLINK_RESTORE_PATH'] = 'placeholder'
        for self.compose_args in (self.migrate, self.ha):
            self.preflight()
        self.services = SERVICES
        self.compose_args = self.rollback
        self.preflight()
        del self.env['FLINK_RESTORE_PATH']
        self.compose_args = self.manual
        self.preflight()
        self.services = (*SERVICES, 'zk')

    def simultaneous_restart(self, services):
        ids = self.compose('ps', '-aq', *services).stdout.split()
        require(len(ids) == len(services), 'unexpected container count')
        containers = json.loads(self.command((*self.docker, 'inspect', *ids)).stdout)
        for container in containers:
            labels = container['Config']['Labels']
            require(labels['com.docker.compose.project'] == self.project and
                    labels['com.docker.compose.service'] in services and
                    container['HostConfig']['RestartPolicy']['Name'] == 'unless-stopped',
                    'unexpected container owner, service or restart policy')
        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            list(pool.map(lambda cid: self.command((*self.docker, 'start', cid)), ids))

    def exercise(self, publish_during_leader_loss, failed_bootstrap):
        batches = fixture_batches(datetime.now(timezone.utc))
        self.headlines = {(input_id(r), r['batch_id']): r['source_columns']['extras'].removeprefix('<PAGE_TITLE>').removesuffix('</PAGE_TITLE>')
                          for rows, _ in batches for r in rows}
        job = self.running_job()
        self.checkpoint(job)
        first, workforce = batches[0]
        self.publish(first)
        norm, silver = fixture_counts(first), fixture_counts(workforce)
        saved = self.check_outputs('before restart', job, norm, silver)
        self.compose('stop', 'taskmanager', 'jobmanager', timeout=90)
        self.compose_args = self.migrate
        self.env['FLINK_RESTORE_PATH'] = saved['external_path']
        if failed_bootstrap:
            # Withhold workers so no native checkpoint can complete.
            self.compose('up', '-d', 'jobmanager', timeout=180)
            job = self.running_job()
            require(not self.rest(f'/jobs/{job}/checkpoints')['latest']['completed'], 'unexpected HA checkpoint')
            self.compose('stop', '-t', '0', 'jobmanager', 'zk', timeout=60)
            self.compose_args = self.rollback
            self.compose('up', '-d', '--no-deps', 'jobmanager', 'taskmanager', timeout=90)
            job = self.running_job()
            restored = self.rest(f'/jobs/{job}/checkpoints')['latest']['restored']
            require(restored and restored['external_path'] == saved['external_path'], 'rollback restore mismatch')
            self.checkpoint(job, after_output=True)
            print('Restored manual snapshot:', restored, flush=True)
            return
        self.compose('up', '-d', timeout=180)
        job = self.running_job()
        require(job == '1' * 32, 'migration job ID mismatch')
        restored = self.rest(f'/jobs/{job}/checkpoints')['latest']['restored']
        print('Migration:', restored, flush=True)
        require(restored and restored['id'] == saved['id'] and restored['external_path'] == saved['external_path'],
                'migration did not restore manual state')
        saved = self.checkpoint(job, after_output=True)
        self.compose_args = self.ha
        del self.env['FLINK_RESTORE_PATH']
        self.compose('up', '-d', '--no-deps', 'jobmanager', timeout=90)
        require(self.running_job() == job, 'recovery job ID mismatch')
        restored = self.rest(f'/jobs/{job}/checkpoints')['latest']['restored']
        require(restored and restored['id'] >= saved['id'] and not restored['is_savepoint'],
                f'bootstrap reused instead of HA: {restored}')
        print('Switched to HA:', restored, flush=True)
        saved = self.checkpoint(job, after_output=True)
        for services, (rows, expected) in zip(
                [('jobmanager',), ('jobmanager', 'taskmanager', 'zk', 'kafka')], batches[1:]):
            print('Stopping:', services, flush=True)
            self.compose('stop', '-t', '0', *services, timeout=60)
            if 'kafka' in services:
                # Reuse a second-batch URL under a new identity so that losing
                # dedup state cannot look like an allowed sink redelivery.
                replay = dict(rows[-1], source_columns=dict(rows[-1]['source_columns']))
                replay['source_columns']['document_identifier'] = batches[1][1][0]['source_columns']['document_identifier']
                replay['source_columns']['gkg_record_id'] = input_id(replay).split('-')[0] + '-5'
                self.headlines[input_id(replay), replay['batch_id']] = self.headlines[input_id(rows[-1]), replay['batch_id']]
                rows = [*rows, replay]
                self.simultaneous_restart(services)
            else:
                if publish_during_leader_loss:
                    self.publish(rows)
                self.compose('up', '-d', '--no-deps', '--no-recreate', 'jobmanager', timeout=120)
            require(self.running_job() == job, 'job identity changed')
            restored = self.rest(f'/jobs/{job}/checkpoints')['latest']['restored']
            require(restored and restored['id'] >= saved['id'] and not restored['is_savepoint'],
                    f'no recent restore: {restored}')
            print('Recovered checkpoint', restored['id'], flush=True)
            if 'kafka' in services or not publish_during_leader_loss:
                # A surviving worker can consume during a leader outage. Keep
                # this case distinct from queued input while all workers are off.
                self.checkpoint(job, after_output=True)
                self.publish(rows)
            norm += fixture_counts(rows)
            silver += fixture_counts(expected)
            saved = self.check_outputs('after restart', job, norm, silver, recovered=True)

        # Test a missing local checkpoint, then restore the files before
        # deleting only this disposable project's checkpoint znodes.
        self.compose('stop', '-t', '0', 'jobmanager', 'taskmanager', timeout=60)
        checkpoints = f'/opt/flink/pilot-state/checkpoints/{job}'
        def move(src, dst):
            self.compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'mv', 'jobmanager', src, dst)
        move(checkpoints, checkpoints + '.hidden')
        self.expect_refusal('missing HA checkpoint state')
        move(checkpoints + '.hidden', checkpoints)
        self.compose('exec', '-T', 'zk', 'zkCli.sh', 'deleteall', f'/flink/gdelt/jobs/{job}/checkpoints')
        self.expect_refusal('missing HA checkpoint pointer')

    def expect_refusal(self, reason):
        attempt = self.compose('run', '--rm', '--no-deps', '-T', 'jobmanager', allow_failure=True)
        require(attempt.returncode and reason in attempt.stderr + attempt.stdout,
                f'expected refusal ({reason}): {attempt}')
        print('Refused:', reason, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local', required=True, action='store_true')
    parser.add_argument('--context', required=True)
    parser.add_argument('--failed-bootstrap', action='store_true')
    parser.add_argument('--publish-during-leader-loss', action='store_true',
                        help='stress at-least-once delivery during leader loss')
    parser.add_argument('--phase-timeout', type=positive_seconds, default=120)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    stack = RebootStack(args.context, args.phase_timeout)
    stack.configure()
    print('Starting', stack.project, flush=True)
    try:
        stack.compose('up', '-d', '--build', timeout=360)
        stack.exercise(args.publish_during_leader_loss, args.failed_bootstrap)
    except Exception:
        print(stack.compose('ps', '-a', allow_failure=True).stdout)
        print(stack.compose('logs', '--tail', '60', 'jobmanager', allow_failure=True).stdout[-4500:])
        raise
    finally:
        stack.compose_args = stack.ha
        stack.compose('down', '--volumes', '-t', '5', timeout=90)
    print('PASS: manual rollback' if args.failed_bootstrap else 'PASS: JobManager and concurrent stack recovery')


if __name__ == '__main__':
    main()
