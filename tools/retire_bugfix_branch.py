#!/usr/bin/env python3
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Retire a bugfix branch in the current repository without checking it out."""

import argparse
import re
import subprocess
import sys


def git(*args):
    # Arguments are passed directly to Git, never interpreted by a shell.
    return subprocess.run(
        ['git', *args], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True).stdout.strip()


def remote_refs(url, *refs):
    output = git('ls-remote', url, *refs)
    return dict((ref, sha) for sha, ref in
                (line.split() for line in output.splitlines()))


def verify_tag(tag_object, commit=None):
    if git('cat-file', '-t', tag_object) != 'tag':
        raise ValueError('The EOL tag must be an annotated, signed tag.')
    git('verify-tag', tag_object)
    target = git('rev-parse', f'{tag_object}^{{commit}}')
    if commit is not None and target != commit:
        raise ValueError('The EOL tag does not point to the branch tip; '
                         'refusing to overwrite it or delete the branch.')


def fetch(url, ref):
    git('fetch', '--no-tags', '--no-write-fetch-head', url, ref)


def retire(url, branch, execute=False):
    branch_ref = f'refs/heads/{branch}'
    tag = f"bugfix-{branch.removeprefix('bugfix/')}-eol"
    tag_ref = f'refs/tags/{tag}'
    refs = remote_refs(url, branch_ref, tag_ref, f'{tag_ref}^{{}}')
    commit = refs.get(branch_ref)
    remote_tag = refs.get(tag_ref)

    if commit is None:
        if remote_tag is None:
            raise ValueError(f'{branch} does not exist and has no EOL tag.')
        if execute:
            fetch(url, tag_ref)
            verify_tag(remote_tag)
            print(f'{branch} is already absent; its signed EOL tag exists.')
        else:
            print(f'{branch} is absent; {tag} exists '
                  '(signature not checked in dry-run).')
        return

    print(f'Branch: {branch} at {commit}')
    print(f'EOL tag: {tag}')
    if remote_tag and refs.get(f'{tag_ref}^{{}}') != commit:
        raise ValueError('The remote EOL tag does not point to the branch '
                         'tip; refusing to delete the branch.')
    if not execute:
        print('Dry-run: would verify or create and push the signed EOL tag, '
              'then delete the branch only if its tip is unchanged.')
        return

    if remote_tag:
        fetch(url, tag_ref)
        verify_tag(remote_tag, commit)
        tag_object = remote_tag
    else:
        fetch(url, branch_ref)
        # Use the captured SHA even if the branch advanced during the fetch.
        # A lease on deletion protects commits added after this snapshot.
        local_tag = git('tag', '--list', tag)
        if local_tag:
            tag_object = git('rev-parse', tag_ref)
            verify_tag(tag_object, commit)
        else:
            git('tag', '-s', tag, commit, '-m', f'EOL {branch}')
            tag_object = git('rev-parse', tag_ref)
            verify_tag(tag_object, commit)
        git('push', '--no-follow-tags', url, f'{tag_ref}:{tag_ref}')

    # Do not delete unless the exact signed tag is present remotely.
    refs = remote_refs(url, tag_ref, f'{tag_ref}^{{}}')
    if (refs.get(tag_ref) != tag_object
            or refs.get(f'{tag_ref}^{{}}') != commit):
        raise ValueError('Remote EOL tag verification failed; '
                         'the branch has not been deleted.')
    git('push', '--no-follow-tags',
        f'--force-with-lease={branch_ref}:{commit}', url, f':{branch_ref}')
    print(f'Retired {branch}; preserved {commit} as {tag}.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('branch', nargs='?',
                        help='branch to retire: bugfix/X.Y')
    parser.add_argument('--remote', default='gerrit',
                        help='configured remote to use (default: gerrit)')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--list', action='store_true',
                         help='list remote bugfix branches and exit')
    actions.add_argument('--execute', action='store_true',
                         help='create/push a signed EOL tag and delete the '
                              'branch (default: dry-run)')
    args = parser.parse_args(argv)
    if args.list and args.branch:
        parser.error('--list does not accept a branch')
    if not args.list and (args.branch is None or not re.fullmatch(
            r'bugfix/[0-9]+\.[0-9]+', args.branch)):
        parser.error('specify a branch matching bugfix/X.Y')
    if args.remote.startswith('-'):
        parser.error('specify a configured remote name')

    try:
        # Resolve the push URL once and use it for reads and writes alike.
        # Refuse multiple destinations rather than partially retiring a branch.
        urls = git('remote', 'get-url', '--push', '--all',
                   args.remote).splitlines()
        if len(urls) != 1 or urls[0].startswith('-'):
            raise ValueError('The remote must have exactly one push URL.')
        url = urls[0]
        print(f'Remote: {args.remote} (push destination)')
        if args.list:
            branches = remote_refs(url, 'refs/heads/bugfix/*')
            for ref in sorted(branches):
                print(ref.removeprefix('refs/heads/'))
            if not branches:
                print('(no bugfix branches)')
        else:
            retire(url, args.branch, execute=args.execute)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr if isinstance(
            exc, subprocess.CalledProcessError) else str(exc)
        print(f'Error: {detail.strip()}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
