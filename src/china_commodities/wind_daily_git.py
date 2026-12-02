"""Publish only data from an isolated local checkout; retain failed pushes."""
import hashlib
from pathlib import Path
import shutil
import os
import stat
import subprocess

from .storage import read_json, write_json_atomic


def git(root, *args, auto_maintenance=True):
    # The initial pull honors normal Git maintenance. A single publication
    # should not run it again on the same shared object store at each step.
    config = [] if auto_maintenance else ['-c', 'maintenance.auto=false', '-c', 'gc.auto=0']
    r=subprocess.run(['git','-C',str(root),*config,*args],capture_output=True,text=True,timeout=120)
    if r.returncode:
        # Avoid echoing remote URLs (which could contain credentials).
        raise RuntimeError(f'git {args[0]} failed (exit {r.returncode}); local checkout retained')
    return r.stdout.rstrip('\r\n')


def digest(root):
    result=hashlib.sha256()
    for path in sorted(Path(root).rglob('*')):
        if path.is_file():
            result.update(path.relative_to(root).as_posix().encode())
            result.update(hashlib.sha256(path.read_bytes()).digest())
    return result.hexdigest()


def remove_checkout(path):
    def writable(function, filename, error):
        os.chmod(filename,stat.S_IRWXU)
        function(filename)
    if Path(path).exists():
        shutil.rmtree(path,onexc=writable)


class Publisher:
    def __init__(self, root, cache, branch='main'):
        self.root,self.cache,self.branch=Path(root).resolve(),Path(cache).resolve(),branch
        self.outbox=self.cache/'outbox'
        self.journal=self.cache/'outbox.json'

    def clean(self):
        if git(self.root,'branch','--show-current')!=self.branch:
            raise RuntimeError('local checkout is not on configured publication branch')
        # Only tracked changes and unpublished data can conflict with this publisher.
        # Git's fast-forward checkout also protects unrelated local files from overwrite.
        if (git(self.root,'status','--porcelain','--untracked-files=no')
                or git(self.root,'ls-files','--others','--exclude-standard','--','data')):
            raise RuntimeError('local checkout has uncommitted changes; nothing auto-committed')

    def sync(self):
        self.clean()
        git(self.root,'pull','--ff-only','origin',self.branch)

    def remove_outbox(self, info):
        if self.outbox.resolve().parent != self.cache:
            raise RuntimeError('publication outbox is outside its cache directory')
        if info.get('checkout_kind') == 'worktree':
            registered = git(self.root, 'worktree', 'list', '--porcelain', '-z').split('\0')
            if any(Path(field[9:]).resolve() == self.outbox for field in registered if field.startswith('worktree ')):
                flags = ('--force',) if info['phase'] == 'creating' else ()
                git(self.root, 'worktree', 'remove', *flags, str(self.outbox))
                return
        remove_checkout(self.outbox)

    def prepare(self, staged_data, base, *, take_ownership=False):
        staged_data = Path(staged_data).resolve(strict=True)
        if take_ownership and (staged_data.name != 'data' or not staged_data.is_relative_to(self.cache)
                               or self.outbox.is_relative_to(staged_data) or staged_data.is_relative_to(self.outbox)):
            raise ValueError('only a private staged data directory inside the publication cache can be moved')
        if self.journal.exists() or self.outbox.exists():
            raise RuntimeError('publication outbox already exists; recover it first')
        self.clean()
        if git(self.root,'rev-parse','HEAD')!=base:
            raise RuntimeError('local HEAD changed during collection')
        for key in ('user.name', 'user.email'):
            if not git(self.root, 'config', '--get', key).strip():
                raise RuntimeError('publication requires a configured Git author')
        self.cache.mkdir(parents=True,exist_ok=True)
        info=dict(root=str(self.root),base=base,phase='creating',checkout_kind='worktree')
        if not take_ownership:
            info['data_digest'] = digest(staged_data)
        write_json_atomic(self.journal,info)
        # The detached checkout shares objects and author configuration with the
        # main repository. Its private index starts at the synchronized baseline.
        git(self.root, 'worktree', 'add', '--detach', '--no-checkout', str(self.outbox), base)
        git(self.outbox, 'read-tree', base)
        outside_data = ('.', ':(top,exclude)data')
        if git(self.outbox, 'ls-files', '--', *outside_data):
            git(self.outbox, 'restore', '--source=HEAD', '--worktree', '--', *outside_data)
        if take_ownership:
            staged_data.rename(self.outbox/'data')
            git(self.outbox, 'add', '--', 'data')
            info['validated_tree'] = git(self.outbox, 'write-tree')
        else:
            shutil.copytree(staged_data,self.outbox/'data')
        info['phase']='prepared'
        write_json_atomic(self.journal,info)

    def recover(self):
        if not self.journal.exists():
            if self.outbox.exists():
                raise RuntimeError('unowned outbox exists; manual inspection required')
            return False
        info=read_json(self.journal)
        if info['root']!=str(self.root):
            raise RuntimeError('outbox belongs to a different repository')
        if info['phase']=='pushed':
            # Cleanup may have been interrupted after deleting the clone. Verify
            # the published commit through the main checkout before finishing.
            self.sync()
            ancestor=subprocess.run(['git','-C',str(self.root),'merge-base','--is-ancestor',
                                     info['commit'],'HEAD'],capture_output=True)
            if ancestor.returncode:
                raise RuntimeError('published commit is not in synchronized history')
            self.remove_outbox(info)
            self.journal.unlink()
            return True
        if info['phase']=='creating':
            # No commit/push is allowed until the complete data tree is prepared.
            if (self.outbox/'.git').exists() and git(self.outbox,'rev-parse','HEAD')!=info['base']:
                raise RuntimeError('unexpected commit in incomplete outbox')
            self.remove_outbox(info)
            self.journal.unlink()
            return False
        head=git(self.outbox,'rev-parse','HEAD')
        if head==info['base']:
            changed=git(self.outbox,'status','--porcelain','--untracked-files=all').splitlines()
            if any(not line[3:].startswith('data/') for line in changed):
                raise RuntimeError('outbox contains non-data changes')
            if 'validated_tree' in info:
                if (any(line[1] != ' ' for line in changed)
                        or git(self.outbox,'write-tree') != info['validated_tree']):
                    raise RuntimeError('prepared data changed; refusing publication')
            else:
                if digest(self.outbox/'data')!=info['data_digest']:
                    raise RuntimeError('prepared data changed; refusing publication')
                git(self.outbox,'add','--','data')
            if git(self.outbox,'diff','--cached','--name-only'):
                git(self.outbox,'commit','-m','chore(data): local Wind daily and catch-up',auto_maintenance=False)
            head=git(self.outbox,'rev-parse','HEAD')
        if head!=info['base']:
            if git(self.outbox,'rev-parse','HEAD^')!=info['base']:
                raise RuntimeError('unexpected outbox history')
            if 'validated_tree' in info and git(self.outbox,'rev-parse','HEAD^{tree}') != info['validated_tree']:
                raise RuntimeError('committed data differs from validated tree')
            if any(not p.startswith('data/') for p in git(self.outbox,'diff','--name-only',info['base'],head).splitlines()):
                raise RuntimeError('outbox commit includes non-data changes')
            if git(self.outbox,'status','--porcelain'):
                raise RuntimeError('committed outbox has unexpected edits')
        git(self.outbox,'fetch','origin',self.branch,auto_maintenance=False)
        remote_head=git(self.outbox,'rev-parse','FETCH_HEAD')
        if remote_head not in {head,info['base']}:
            # A race never invokes force-push or silently resolves generated-data conflicts.
            ancestor=subprocess.run(['git','-C',str(self.outbox),'merge-base','--is-ancestor',head,remote_head],capture_output=True)
            if ancestor.returncode:
                raise RuntimeError('remote advanced independently; inspect retained outbox before retry')
        elif remote_head!=head:
            git(self.outbox,'push','origin',f'HEAD:refs/heads/{self.branch}')
            remote_head=head
        info.update(phase='pushed',commit=head)
        write_json_atomic(self.journal,info)
        if info.get('checkout_kind') == 'worktree':
            # Fetch or successful ordinary push confirmed this exact remote tip.
            # Its objects are already local, including when another writer advanced it.
            self.clean()
            git(self.root, 'merge', '--ff-only', remote_head, auto_maintenance=False)
        else:
            self.sync()  # Recover an isolated clone prepared by a previous version.
        self.remove_outbox(info)
        self.journal.unlink()
        return True
