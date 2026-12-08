#!/usr/bin/env python3
from contextlib import closing
import argparse
import multiprocessing
import os
import os.path
import re
import socket
import subprocess
import sys
import time
import traceback
import urllib.parse
from importlib.metadata import PackageNotFoundError, version
import bs4
import dulwich.index
import dulwich.objects
import dulwich.pack
import requests
import socks
import urllib3
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich_argparse import RawDescriptionRichHelpFormatter


BANNER = r"""
 ____  __ _____    _____ __ __ ___  __  _____ _____ _____
(( ___ ||  ||   _  ||  ) || || || \/ || ||_// ||==  ||_//
 \\_|| ||  ||      ||_// \\_// ||    || ||    ||___ || \\
""".strip("\n")


_COLOR_ENABLED = (
    sys.stdout.isatty()
    and "NO_COLOR" not in os.environ
    and os.environ.get("GIT_DUMPER_NO_COLOR") != "1"
)
_VERBOSE = os.environ.get("GIT_DUMPER_VERBOSE") == "1"


class Color:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    CYAN = "\033[36m"


def printf(fmt, *args, file=sys.stdout):
    if args:
        fmt = fmt % args

    file.write(fmt)
    file.flush()


def configure_console(no_color=False, verbose=False):
    """Configure terminal styling before worker processes are started."""
    global _COLOR_ENABLED, _VERBOSE
    if no_color:
        os.environ["GIT_DUMPER_NO_COLOR"] = "1"
    else:
        os.environ.pop("GIT_DUMPER_NO_COLOR", None)
    if verbose:
        os.environ["GIT_DUMPER_VERBOSE"] = "1"
    else:
        os.environ.pop("GIT_DUMPER_VERBOSE", None)
    _COLOR_ENABLED = not no_color and "NO_COLOR" not in os.environ and sys.stdout.isatty()
    _VERBOSE = verbose


def styled(text, *styles):
    if not _COLOR_ENABLED:
        return str(text)
    return "%s%s%s" % ("".join(styles), text, Color.RESET)


def log(level, fmt, *args, file=None):
    if file is None:
        file = sys.stderr if level == "error" else sys.stdout

    markers = {
        "info": ("*", Color.CYAN),
        "success": ("+", Color.GREEN),
        "warning": ("!", Color.YELLOW),
        "error": ("x", Color.RED),
    }
    marker, color = markers[level]
    message = fmt % args if args else fmt
    printf("%s %s\n", styled("[%s]" % marker, color, Color.BOLD), message, file=file)


def stage(title):
    printf("\n%s\n", styled(title, Color.BOLD, Color.BLUE))


def print_header(url, directory, jobs, timeout, insecure=False):
    printf("%s\n", styled("git-dumper", Color.BOLD, Color.CYAN))
    printf("  %s %s\n", styled("%-9s" % "target", Color.DIM), url)
    printf("  %s %s\n", styled("%-9s" % "output", Color.DIM), directory)
    printf("  %s %d workers, %ds timeout\n", styled("%-9s" % "runtime", Color.DIM), jobs, timeout)
    if insecure:
        printf(
            "  %s %s\n",
            styled("%-9s" % "TLS", Color.DIM),
            styled("certificate verification disabled", Color.YELLOW, Color.BOLD),
        )


def format_size(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return "%.1f %s" % (value, unit) if unit != "B" else "%d B" % value
        value /= 1024


def directory_stats(directory):
    file_count = 0
    total_size = 0
    for dirpath, _, filenames in os.walk(directory):
        for filename in filenames:
            filepath = os.path.join(dirpath, filename)
            try:
                total_size += os.path.getsize(filepath)
                file_count += 1
            except OSError:
                pass
    return file_count, total_size


def print_summary(directory, started_at, checkout_ok):
    file_count, total_size = directory_stats(directory)
    elapsed = time.monotonic() - started_at
    noun = "file" if file_count == 1 else "files"
    if checkout_ok:
        result = styled("Dump complete", Color.BOLD, Color.GREEN)
    else:
        result = styled("Dump complete with warnings", Color.BOLD, Color.YELLOW)
    printf(
        "\n%s  %d %s, %s in %.1fs\n",
        result,
        file_count,
        noun,
        format_size(total_size),
        elapsed,
    )
    printf("%s\n", styled(directory, Color.DIM))


def print_http_result(filepath, response, detail=None, verbose_only=False):
    status = response.status_code
    if not _VERBOSE and (verbose_only or status == 404):
        return

    if 200 <= status < 300:
        color = Color.GREEN
    elif 300 <= status < 400:
        color = Color.CYAN
    elif status == 404:
        color = Color.DIM
    else:
        color = Color.YELLOW

    suffix = ""
    if detail:
        suffix = "  %s" % styled(detail, Color.DIM)
    printf("  %s  %s%s\n", styled("%3d" % status, color, Color.BOLD), filepath, suffix)


def print_skipped(filepath):
    if _VERBOSE:
        printf("  %s  %s\n", styled("skip", Color.DIM), filepath)


def package_version():
    try:
        return version("git-dumper")
    except PackageNotFoundError:
        return "source"


def progress_item(task):
    value = str(task).rstrip("/") or str(task)
    if re.fullmatch(r"[0-9a-f]{40}", value):
        value = "%s/%s" % (value[:2], value[2:])
    else:
        value = os.path.basename(value) or value
    if len(value) > 48:
        value = "%s…%s" % (value[:22], value[-25:])
    return value


def is_html(response):
    """ Return True if the response is a HTML webpage """
    return (
        "Content-Type" in response.headers
        and "text/html" in response.headers["Content-Type"].lower()
    )


def is_safe_path(path):
    """ Prevent directory traversal attacks """
    if path.startswith("/"):
        return False

    safe_path = os.path.expanduser("~")
    return (
        os.path.commonpath(
            (os.path.realpath(os.path.join(safe_path, path)), safe_path)
        )
        == safe_path
    )


def get_indexed_files(response):
    """ Return all the files in the directory index webpage """
    html = bs4.BeautifulSoup(response.text, "html.parser")
    files = []

    for link in html.find_all("a"):
        href = link.get("href")
        if not href:
            continue
        url = urllib.parse.urlparse(href)

        if (
            url.path
            and is_safe_path(url.path)
            and not url.scheme
            and not url.netloc
        ):
            files.append(url.path)

    return files


def verify_response(response, any_status=False):
    if not any_status and response.status_code != 200:
        return False, "HTTP %d" % response.status_code
    elif (
        "Content-Length" in response.headers
        and response.headers["Content-Length"] == "0"
    ):
        return False, "empty response"
    elif (
        "Content-Type" in response.headers
        and "text/html" in response.headers["Content-Type"].lower()
    ):
        return False, "HTML response"
    else:
        return True, None


def create_intermediate_dirs(path):
    """ Create intermediate directories, if necessary """

    dirname, basename = os.path.split(path)

    if dirname and not os.path.exists(dirname):
        try:
            os.makedirs(dirname)
        except FileExistsError:
            pass  # race condition


def get_referenced_sha1(obj_file):
    """ Return all the referenced SHA1 in the given object file """
    objs = []

    if isinstance(obj_file, dulwich.objects.Commit):
        objs.append(obj_file.tree.decode())

        for parent in obj_file.parents:
            objs.append(parent.decode())
    elif isinstance(obj_file, dulwich.objects.Tree):
        for item in obj_file.iteritems():
            objs.append(item.sha.decode())
    elif isinstance(obj_file, dulwich.objects.Blob):
        pass
    elif isinstance(obj_file, dulwich.objects.Tag):
        pass
    else:
        log("error", "Unexpected Git object type: %r", obj_file)
        sys.exit(1)

    return objs


class Worker(multiprocessing.Process):
    """ Worker for process_tasks """

    def __init__(self, pending_tasks, tasks_done, args):
        super().__init__()
        self.daemon = True
        self.pending_tasks = pending_tasks
        self.tasks_done = tasks_done
        self.args = args

    def run(self):
        # initialize process
        self.init(*self.args)

        # fetch and do tasks
        while True:
            task = self.pending_tasks.get(block=True)

            if task is None:  # end signal
                return

            self.tasks_done.put(("started", task, None, False))
            try:
                result = self.do_task(task, *self.args)
                failed = False
            except requests.RequestException as error:
                log("error", "Request failed for %s: %s", task, error)
                result = []
                failed = True
            except Exception:
                log("error", "Task %s raised an unexpected exception", task)
                traceback.print_exc()
                result = []
                failed = True

            assert isinstance(
                result, list
            ), "do_task() should return a list of tasks"

            self.tasks_done.put(("finished", task, result, failed))

    def init(self, *args):
        raise NotImplementedError

    def do_task(self, task, *args):
        raise NotImplementedError


def process_tasks(
    initial_tasks,
    worker,
    jobs,
    args=(),
    tasks_done=None,
    description="Processing",
):
    """ Process tasks in parallel """

    if not initial_tasks:
        log("info", "No matching paths discovered")
        return 0

    tasks_seen = set(tasks_done) if tasks_done else set()
    pending_tasks = multiprocessing.Queue()
    tasks_done = multiprocessing.Queue()
    num_pending_tasks = 0

    # add all initial tasks in the queue
    for task in initial_tasks:
        assert task is not None

        if task not in tasks_seen:
            pending_tasks.put(task)
            num_pending_tasks += 1
            tasks_seen.add(task)

    if num_pending_tasks == 0:
        log("info", "All discovered paths are already available")
        return 0

    num_total_tasks = num_pending_tasks

    # initialize processes
    processes = [worker(pending_tasks, tasks_done, args) for _ in range(jobs)]

    # launch them all
    for p in processes:
        p.start()

    # collect task results
    progress = Progress(
        SpinnerColumn(style="cyan"),
        TextColumn("{task.description}", markup=False),
        BarColumn(
            bar_width=None,
            style="blue",
            complete_style="green",
            finished_style="green",
        ),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=Console(
            force_terminal=sys.stdout.isatty(),
            no_color=not _COLOR_ENABLED,
        ),
        disable=not sys.stdout.isatty() or _VERBOSE,
        expand=True,
    )

    num_processed_tasks = 0
    num_failed_tasks = 0
    with progress:
        progress_task = progress.add_task(
            "%s […]" % description,
            total=num_total_tasks,
        )
        while num_pending_tasks > 0:
            event, completed_task, task_result, failed = tasks_done.get(block=True)
            progress.update(
                progress_task,
                description="%s [%s]" % (
                    description,
                    progress_item(completed_task),
                ),
            )
            if event == "started":
                continue

            num_pending_tasks -= 1
            num_processed_tasks += 1
            num_failed_tasks += int(failed)
            progress.update(progress_task, advance=1)

            for task in task_result:
                assert task is not None

                if task not in tasks_seen:
                    pending_tasks.put(task)
                    num_pending_tasks += 1
                    num_total_tasks += 1
                    tasks_seen.add(task)
                    progress.update(progress_task, total=num_total_tasks)

    # send termination signal (task=None)
    for _ in range(jobs):
        pending_tasks.put(None)

    # join all
    for p in processes:
        p.join()

    if num_failed_tasks:
        log(
            "warning",
            "%d paths processed, %d failed",
            num_processed_tasks,
            num_failed_tasks,
        )
    else:
        log("success", "%d paths processed", num_processed_tasks)
    return num_failed_tasks


def create_session(
    url,
    retry,
    http_headers,
    client_cert_p12,
    client_cert_p12_password,
    insecure=False,
):
    session = requests.Session()
    session.headers = http_headers
    session.verify = not insecure
    if insecure:
        # Worker processes create their own sessions, so suppress the warning
        # here instead of relying on configuration in the parent process.
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    if client_cert_p12:
        try:
            from requests_pkcs12 import Pkcs12Adapter
        except ImportError as error:
            raise RuntimeError("PKCS#12 support requires requests-pkcs12") from error
        session.mount(url, Pkcs12Adapter(
            pkcs12_filename=client_cert_p12,
            pkcs12_password=client_cert_p12_password,
        ))
    else:
        session.mount(url, requests.adapters.HTTPAdapter(max_retries=retry))
    return session


class DownloadWorker(Worker):
    """ Download a list of files """

    def init(
        self,
        url,
        directory,
        retry,
        timeout,
        http_headers,
        client_cert_p12=None,
        client_cert_p12_password=None,
        method="GET",
        any_status=False,
        insecure=False,
    ):
        self.session = create_session(
            url,
            retry,
            http_headers,
            client_cert_p12,
            client_cert_p12_password,
            insecure=insecure,
        )

    def do_task(
        self,
        filepath,
        url,
        directory,
        retry,
        timeout,
        http_headers,
        client_cert_p12=None,
        client_cert_p12_password=None,
        method="GET",
        any_status=False,
        insecure=False,
    ):
        if os.path.isfile(os.path.join(directory, filepath)):
            print_skipped(filepath)
            return []

        with closing(
            self.session.request(
                method,
                "%s/%s" % (url, filepath),
                allow_redirects=False,
                stream=True,
                timeout=timeout,
            )
        ) as response:
            valid, error_message = verify_response(response, any_status)
            detail = error_message if response.status_code == 200 else None
            print_http_result(filepath, response, detail, verbose_only=True)
            if not valid:
                return []

            abspath = os.path.abspath(os.path.join(directory, filepath))
            create_intermediate_dirs(abspath)

            # write file
            with open(abspath, "wb") as f:
                for chunk in response.iter_content(4096):
                    f.write(chunk)

            return []


class RecursiveDownloadWorker(DownloadWorker):
    """ Download a directory recursively """

    def do_task(
        self,
        filepath,
        url,
        directory,
        retry,
        timeout,
        http_headers,
        client_cert_p12=None,
        client_cert_p12_password=None,
        method="GET",
        any_status=False,
        insecure=False,
    ):
        if os.path.isfile(os.path.join(directory, filepath)):
            print_skipped(filepath)
            return []

        with closing(
            self.session.request(
                method,
                "%s/%s" % (url, filepath),
                allow_redirects=False,
                stream=True,
                timeout=timeout,
            )
        ) as response:
            if (
                response.status_code in (301, 302)
                and "Location" in response.headers
                and response.headers["Location"].endswith(filepath + "/")
            ):
                print_http_result(
                    filepath,
                    response,
                    "directory redirect",
                    verbose_only=True,
                )
                return [filepath + "/"]

            if filepath.endswith("/"):  # directory index
                print_http_result(
                    filepath,
                    response,
                    "directory index",
                    verbose_only=True,
                )
                assert is_html(response)

                return [
                    filepath + filename
                    for filename in get_indexed_files(response)
                ]
            else:  # file
                valid, error_message = verify_response(response, any_status)
                detail = error_message if response.status_code == 200 else None
                print_http_result(filepath, response, detail, verbose_only=True)
                if not valid:
                    return []

                abspath = os.path.abspath(os.path.join(directory, filepath))
                create_intermediate_dirs(abspath)

                # write file
                with open(abspath, "wb") as f:
                    for chunk in response.iter_content(4096):
                        f.write(chunk)

                return []


class FindRefsWorker(DownloadWorker):
    """ Find refs/ """

    def do_task(
        self,
        filepath,
        url,
        directory,
        retry,
        timeout,
        http_headers,
        client_cert_p12=None,
        client_cert_p12_password=None,
        method="GET",
        any_status=False,
        insecure=False,
    ):
        response = self.session.request(
            method, "%s/%s" % (url, filepath), allow_redirects=False, timeout=timeout
        )

        valid, error_message = verify_response(response, any_status)
        detail = error_message if response.status_code == 200 else None
        print_http_result(filepath, response, detail, verbose_only=True)
        if not valid:
            return []

        abspath = os.path.abspath(os.path.join(directory, filepath))
        create_intermediate_dirs(abspath)

        # write file
        with open(abspath, "w") as f:
            f.write(response.text)

        # find refs
        tasks = []

        for ref in re.findall(
            r"(refs(/[a-zA-Z0-9\-\.\_\*]+)+)", response.text
        ):
            ref = ref[0]
            if not ref.endswith("*") and is_safe_path(ref):
                tasks.append(".git/%s" % ref)
                tasks.append(".git/logs/%s" % ref)

        return tasks


class FindObjectsWorker(DownloadWorker):
    """ Find objects """

    def do_task(
        self,
        obj,
        url,
        directory,
        retry,
        timeout,
        http_headers,
        client_cert_p12=None,
        client_cert_p12_password=None,
        method="GET",
        any_status=False,
        insecure=False,
    ):
        filepath = ".git/objects/%s/%s" % (obj[:2], obj[2:])

        if os.path.isfile(os.path.join(directory, filepath)):
            print_skipped(filepath)
        else:
            response = self.session.request(
                method,
                "%s/%s" % (url, filepath),
                allow_redirects=False,
                timeout=timeout,
            )
            valid, error_message = verify_response(response, any_status)
            detail = error_message if response.status_code == 200 else None
            print_http_result(filepath, response, detail, verbose_only=True)
            if not valid:
                return []

            abspath = os.path.abspath(os.path.join(directory, filepath))
            create_intermediate_dirs(abspath)

            # write file
            with open(abspath, "wb") as f:
                f.write(response.content)

        abspath = os.path.abspath(os.path.join(directory, filepath))
        # parse object file to find other objects
        obj_file = dulwich.objects.ShaFile.from_path(abspath)
        return get_referenced_sha1(obj_file)


def sanitize_file(filepath):
    """ Inplace comment out possibly unsafe lines based on regex """
    assert os.path.isfile(filepath), "%s is not a file" % filepath

    UNSAFE=r"^\s*fsmonitor|sshcommand|askpass|editor|pager"

    with open(filepath, 'r+') as f:
        content = f.read()
        modified_content = re.sub(UNSAFE, r'# \g<0>', content, flags=re.IGNORECASE)
        if content != modified_content:
            log("warning", "Disabled unsafe commands in %s", filepath)
            f.seek(0)
            f.write(modified_content)
            f.truncate()


def checkout_repository(directory, environment):
    """Sanitize Git configuration and restore the repository working tree."""
    stage("Restore working tree")
    config_path = os.path.join(directory, ".git", "config")
    if os.path.isfile(config_path):
        sanitize_file(config_path)
    else:
        log("warning", "Git configuration was not recovered")

    result = subprocess.run(
        ["git", "checkout", "."],
        cwd=directory,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode == 0:
        log("success", "Working tree restored")
    else:
        reason = result.stderr.strip().splitlines()
        detail = reason[-1] if reason else "git checkout exited with status %d" % result.returncode
        log("warning", "Working tree could not be fully restored: %s", detail)

    return result.returncode


def fetch_git(
    url,
    directory,
    jobs,
    retry,
    timeout,
    http_headers,
    branches=None,
    client_cert_p12=None,
    client_cert_p12_password=None,
    method="GET",
    any_status=False,
    insecure=False,
):
    """ Dump a git repository into the output directory """

    assert os.path.isdir(directory), "%s is not a directory" % directory
    assert jobs >= 1, "invalid number of jobs"
    assert retry >= 1, "invalid number of retries"
    assert timeout >= 1, "invalid timeout"

    started_at = time.monotonic()
    directory = os.path.abspath(directory)
    url = url.rstrip("/")
    if url.endswith("HEAD"):
        url = url[:-4]
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    url = url.rstrip("/")

    print_header(url, directory, jobs, timeout, insecure)

    try:
        session = create_session(
            url,
            retry,
            http_headers,
            client_cert_p12,
            client_cert_p12_password,
            insecure,
        )
    except (RuntimeError, OSError, ValueError) as error:
        log("error", "Unable to configure the HTTP session: %s", error)
        return 1
    if os.listdir(directory):
        log("warning", "Destination is not empty; existing files will be preserved")

    # check for /.git/HEAD
    stage("Check repository exposure")
    try:
        response = session.request(
            method,
            "%s/.git/HEAD" % url,
            timeout=timeout,
            allow_redirects=False
        )
    except requests.exceptions.SSLError as error:
        log("error", "TLS handshake failed: %s", error)
        log("info", "For a private CA, set REQUESTS_CA_BUNDLE to its PEM bundle")
        log("info", "Use -k/--insecure to bypass certificate verification")
        return 1
    except requests.RequestException as error:
        log("error", "Unable to connect to %s: %s", url, error)
        return 1

    valid, error_message = verify_response(response, any_status)
    detail = error_message if response.status_code == 200 else None
    print_http_result(".git/HEAD", response, detail)
    if not valid:
        log("error", "The repository HEAD could not be retrieved")
        return 1
    elif not re.match(r"^(ref:.*|[0-9a-f]{40}$)", response.text.strip()):
        log("error", "%s/.git/HEAD does not contain a valid Git HEAD", url)
        return 1

    # set up environment to ensure proxy usage
    environment = os.environ.copy()
    configured_proxy = socks.getdefaultproxy()
    if configured_proxy is not None:
        proxy_types = {
            socks.PROXY_TYPE_HTTP: "http",
            socks.PROXY_TYPE_SOCKS4: "socks4h",
            socks.PROXY_TYPE_SOCKS5: "socks5h",
        }
        proxy_scheme = proxy_types[configured_proxy[0]]
        environment["ALL_PROXY"] = "%s://%s:%s" % (
            proxy_scheme,
            configured_proxy[1],
            configured_proxy[2],
        )

    worker_failures = 0
    worker_args = (
        url,
        directory,
        retry,
        timeout,
        http_headers,
        client_cert_p12,
        client_cert_p12_password,
        method,
        any_status,
        insecure,
    )

    # check for directory listing
    try:
        response = session.request(
            method,
            "%s/.git/" % url,
            allow_redirects=False,
            timeout=timeout,
        )
        print_http_result(".git/", response, "directory listing probe")
    except requests.RequestException as error:
        log("warning", "Directory listing probe failed: %s", error)
        response = None

    if (
        response is not None
        and (response.status_code == 200 or any_status)
        and is_html(response)
        and "HEAD" in get_indexed_files(response)
    ):
        stage("Download exposed Git directory")
        worker_failures += process_tasks(
            [".git/", ".gitignore"],
            RecursiveDownloadWorker,
            jobs,
            args=worker_args,
            description="Downloading",
        )
        checkout_result = checkout_repository(directory, environment)
        print_summary(
            directory,
            started_at,
            checkout_result == 0 and worker_failures == 0,
        )
        return 0

    # no directory listing
    stage("Download common Git files")
    tasks = [
        ".gitignore",
        ".git/COMMIT_EDITMSG",
        ".git/description",
        ".git/hooks/applypatch-msg.sample",
        ".git/hooks/commit-msg.sample",
        ".git/hooks/post-commit.sample",
        ".git/hooks/post-receive.sample",
        ".git/hooks/post-update.sample",
        ".git/hooks/pre-applypatch.sample",
        ".git/hooks/pre-commit.sample",
        ".git/hooks/pre-push.sample",
        ".git/hooks/pre-rebase.sample",
        ".git/hooks/pre-receive.sample",
        ".git/hooks/prepare-commit-msg.sample",
        ".git/hooks/update.sample",
        ".git/index",
        ".git/info/exclude",
        ".git/objects/info/packs",
    ]
    worker_failures += process_tasks(
        tasks,
        DownloadWorker,
        jobs,
        args=worker_args,
        description="Downloading",
    )

    # find refs
    stage("Discover references")
    tasks = [
        ".git/FETCH_HEAD",
        ".git/HEAD",
        ".git/ORIG_HEAD",
        ".git/config",
        ".git/info/refs",
        ".git/logs/HEAD",
        ".git/logs/refs/heads/main",
        ".git/logs/refs/heads/master",
        ".git/logs/refs/heads/staging",
        ".git/logs/refs/heads/production",
        ".git/logs/refs/heads/development",
        ".git/logs/refs/remotes/origin/HEAD",
        ".git/logs/refs/remotes/origin/main",
        ".git/logs/refs/remotes/origin/master",
        ".git/logs/refs/remotes/origin/staging",
        ".git/logs/refs/remotes/origin/production",
        ".git/logs/refs/remotes/origin/development",
        ".git/logs/refs/stash",
        ".git/packed-refs",
        ".git/refs/heads/main",
        ".git/refs/heads/master",
        ".git/refs/heads/staging",
        ".git/refs/heads/production",
        ".git/refs/heads/development",
        ".git/refs/remotes/origin/HEAD",
        ".git/refs/remotes/origin/main",
        ".git/refs/remotes/origin/master",
        ".git/refs/remotes/origin/staging",
        ".git/refs/remotes/origin/production",
        ".git/refs/remotes/origin/development",
        ".git/refs/stash",
        ".git/refs/wip/wtree/refs/heads/main",
        ".git/refs/wip/wtree/refs/heads/master",
        ".git/refs/wip/wtree/refs/heads/staging",
        ".git/refs/wip/wtree/refs/heads/production",
        ".git/refs/wip/wtree/refs/heads/development",
        ".git/refs/wip/index/refs/heads/main",
        ".git/refs/wip/index/refs/heads/master",
        ".git/refs/wip/index/refs/heads/staging",
        ".git/refs/wip/index/refs/heads/production",
        ".git/refs/wip/index/refs/heads/development"
    ]

    # include user-specified branches
    if branches:
        for branch in branches:
            if not re.match(r'^[A-Za-z0-9\-\._]+$', branch):
                log("warning", "Ignoring invalid branch name %r", branch)
                continue
            tasks.extend(
                [
                    f".git/logs/refs/heads/{branch}",
                    f".git/refs/heads/{branch}",
                    f".git/logs/refs/remotes/origin/{branch}",
                    f".git/refs/remotes/origin/{branch}",
                    f".git/refs/wip/wtree/refs/heads/{branch}",
                    f".git/refs/wip/index/refs/heads/{branch}",
                ]
            )

    worker_failures += process_tasks(
        tasks,
        FindRefsWorker,
        jobs,
        args=worker_args,
        description="Discovering",
    )

    # find packs
    stage("Download pack files")
    tasks = []

    # use .git/objects/info/packs to find packs
    info_packs_path = os.path.join(
        directory, ".git", "objects", "info", "packs"
    )
    if os.path.exists(info_packs_path):
        with open(info_packs_path, "r") as f:
            info_packs = f.read()

        for sha1 in re.findall(r"pack-([a-f0-9]{40})\.pack", info_packs):
            tasks.append(".git/objects/pack/pack-%s.idx" % sha1)
            tasks.append(".git/objects/pack/pack-%s.pack" % sha1)

    worker_failures += process_tasks(
        tasks,
        DownloadWorker,
        jobs,
        args=worker_args,
        description="Downloading",
    )

    # find objects
    stage("Discover Git objects")
    objs = set()
    packed_objs = set()

    # .git/packed-refs, .git/info/refs, .git/refs/*, .git/logs/*
    files = [
        os.path.join(directory, ".git", "packed-refs"),
        os.path.join(directory, ".git", "info", "refs"),
        os.path.join(directory, ".git", "FETCH_HEAD"),
        os.path.join(directory, ".git", "ORIG_HEAD"),
    ]
    for dirpath, _, filenames in os.walk(
        os.path.join(directory, ".git", "refs")
    ):
        for filename in filenames:
            files.append(os.path.join(dirpath, filename))
    for dirpath, _, filenames in os.walk(
        os.path.join(directory, ".git", "logs")
    ):
        for filename in filenames:
            files.append(os.path.join(dirpath, filename))

    for filepath in files:
        if not os.path.exists(filepath):
            continue

        with open(filepath, "r") as f:
            content = f.read()

        for obj in re.findall(r"(^|\s)([a-f0-9]{40})($|\s)", content):
            obj = obj[1]
            objs.add(obj)

    # use .git/index to find objects
    index_path = os.path.join(directory, ".git", "index")
    if os.path.exists(index_path):
        # A corrupt/garbage index (e.g. an error page saved via --any-status)
        # must not abort the whole dump; skip it and rely on other sources.
        try:
            index = dulwich.index.Index(index_path)

            for entry in index.iterobjects():
                objs.add(entry[1].decode())
        except Exception as e:
            log("warning", "Skipping an unreadable .git/index: %s", e)

    # use packs to find more objects to fetch, and objects that are packed
    pack_file_dir = os.path.join(directory, ".git", "objects", "pack")
    if os.path.isdir(pack_file_dir):
        for filename in os.listdir(pack_file_dir):
            if filename.startswith("pack-") and filename.endswith(".pack"):
                pack_data_path = os.path.join(pack_file_dir, filename)
                pack_idx_path = os.path.join(
                    pack_file_dir, filename[:-5] + ".idx"
                )
                # A corrupt pack/idx (e.g. an error page saved via --any-status)
                # must not abort the dump; skip it and continue.
                try:
                    pack_data = dulwich.pack.PackData(pack_data_path, object_format=dulwich.object_format.DEFAULT_OBJECT_FORMAT)
                    pack_idx = dulwich.pack.load_pack_index(pack_idx_path, object_format=dulwich.object_format.DEFAULT_OBJECT_FORMAT)
                    pack = dulwich.pack.Pack.from_objects(pack_data, pack_idx)

                    for obj_file in pack.iterobjects():
                        packed_objs.add(obj_file.sha().hexdigest())
                        objs |= set(get_referenced_sha1(obj_file))
                except Exception as e:
                    log("warning", "Skipping unreadable pack %s: %s", filename, e)

    # fetch all objects
    stage("Download Git objects")
    worker_failures += process_tasks(
        objs,
        FindObjectsWorker,
        jobs,
        args=worker_args,
        tasks_done=packed_objs,
        description="Downloading",
    )

    checkout_result = checkout_repository(directory, environment)
    print_summary(
        directory,
        started_at,
        checkout_result == 0 and worker_failures == 0,
    )

    return 0


def main():
    if "--no-color" in sys.argv[1:]:
        os.environ["NO_COLOR"] = "1"

    RawDescriptionRichHelpFormatter.help_markup = True
    RawDescriptionRichHelpFormatter.text_markup = True
    RawDescriptionRichHelpFormatter.group_name_formatter = staticmethod(
        lambda name: "HTTP" if name == "HTTP" else name.title()
    )
    RawDescriptionRichHelpFormatter.styles["argparse.prog"] = "bold cyan"
    RawDescriptionRichHelpFormatter.styles["argparse.groups"] = "bold cyan"
    RawDescriptionRichHelpFormatter.styles["argparse.args"] = "bold yellow"
    RawDescriptionRichHelpFormatter.styles["argparse.metavar"] = "bold magenta"

    parser = argparse.ArgumentParser(
        usage="%(prog)s [OPTIONS] URL DIR",
        description=(
            "[bold cyan]%s\n[/]\n"
            "[dim]Recover an exposed Git repository from a web server.[/]"
        ) % BANNER,
        epilog=(
            "[bold]Examples[/]\n"
            "  git-dumper https://example.com project\n"
            "  git-dumper --proxy 127.0.0.1:8080 https://example.com project"
        ),
        formatter_class=RawDescriptionRichHelpFormatter,
        add_help=False,
    )
    parser.add_argument("url", metavar="URL", help="target website URL")
    parser.add_argument("directory", metavar="DIR", help="output directory")

    general = parser.add_argument_group("General")
    general.add_argument(
        "-h",
        "--help",
        action="help",
        help="show this help message and exit",
    )
    general.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {package_version()}",
        help="show version and exit",
    )

    http = parser.add_argument_group("HTTP")
    http.add_argument("--proxy", help="proxy, e.g. 127.0.0.1:8080 or socks5:host:port")
    http.add_argument(
        "-X",
        "--method",
        type=str,
        default="GET",
        help="HTTP method for every request (default: GET)",
    )
    http.add_argument(
        "--any-status",
        action="store_true",
        help="accept non-200 responses with a non-empty, non-HTML body",
    )
    http.add_argument(
        "-k",
        "--insecure",
        action="store_true",
        help="disable TLS certificate verification",
    )
    http.add_argument("--client-cert-p12", metavar="FILE", help="PKCS#12 client certificate")
    http.add_argument(
        "--client-cert-p12-password",
        metavar="PASSWORD",
        help="password for the client certificate",
    )
    http.add_argument(
        "-u",
        "--user-agent",
        default="Mozilla/5.0 (Windows NT 10.0; rv:78.0) Gecko/20100101 Firefox/78.0",
        help="User-Agent header",
    )
    http.add_argument(
        "-H",
        "--header",
        action="append",
        metavar="NAME=VALUE",
        help="additional HTTP header; repeatable",
    )

    performance = parser.add_argument_group("Performance")
    performance.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=10,
        help="simultaneous requests (default: 10)",
    )
    performance.add_argument(
        "-r",
        "--retry",
        type=int,
        default=3,
        help="request attempts before giving up (default: 3)",
    )
    performance.add_argument(
        "-t",
        "--timeout",
        type=int,
        default=3,
        help="request timeout in seconds (default: 3)",
    )

    discovery = parser.add_argument_group("Discovery")
    discovery.add_argument(
        "-b",
        "--branch",
        dest="branches",
        action="append",
        metavar="BRANCH",
        help="additional branch to probe; repeatable",
    )

    output = parser.add_argument_group("Output")
    output.add_argument(
        "--no-color",
        action="store_true",
        help="disable terminal colors",
    )
    output.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show every response and skipped file",
    )
    args = parser.parse_args()
    configure_console(args.no_color, args.verbose)

    # method
    args.method = args.method.upper()

    # jobs
    if args.jobs < 1:
        parser.error("invalid number of jobs, got `%d`" % args.jobs)

    # retry
    if args.retry < 1:
        parser.error("invalid number of retries, got `%d`" % args.retry)

    # timeout
    if args.timeout < 1:
        parser.error("invalid timeout, got `%d`" % args.timeout)

    # header
    http_headers = {"User-Agent": args.user_agent}
    if args.header:
        for header in args.header:
            tokens = header.split("=", maxsplit=1)
            if len(tokens) != 2:
                parser.error(
                    "http header must have the form NAME=VALUE, got `%s`"
                    % header
                )
            name, value = tokens
            http_headers[name.strip()] = value.strip()

    # proxy
    if args.proxy:
        proxy_valid = False

        for pattern, proxy_type in [
            (r"^socks5:(.*):(\d+)$", socks.PROXY_TYPE_SOCKS5),
            (r"^socks4:(.*):(\d+)$", socks.PROXY_TYPE_SOCKS4),
            (r"^http://(.*):(\d+)$", socks.PROXY_TYPE_HTTP),
            (r"^(.*):(\d+)$", socks.PROXY_TYPE_SOCKS5),
        ]:
            m = re.match(pattern, args.proxy)
            if m:
                socks.setdefaultproxy(proxy_type, m.group(1), int(m.group(2)))
                socket.socket = socks.socksocket
                proxy_valid = True
                break

        if not proxy_valid:
            parser.error("invalid proxy, got `%s`" % args.proxy)

    # output directory
    if not os.path.exists(args.directory):
        os.makedirs(args.directory)

    if not os.path.isdir(args.directory):
        parser.error("`%s` is not a directory" % args.directory)

    # client certificate
    if args.client_cert_p12:
        if not os.path.exists(args.client_cert_p12):
            parser.error(
                "client certificate `%s` does not exist" % args.client_cert_p12
            )

        if not os.path.isfile(args.client_cert_p12):
            parser.error(
                "client certificate `%s` is not a file" % args.client_cert_p12
            )

        if args.client_cert_p12_password is None:
            parser.error("client certificate password is required")

    # fetch everything
    sys.exit(
        fetch_git(
            args.url,
            args.directory,
            args.jobs,
            args.retry,
            args.timeout,
            http_headers,
            branches=args.branches,
            client_cert_p12=args.client_cert_p12,
            client_cert_p12_password=args.client_cert_p12_password,
            method=args.method,
            any_status=args.any_status,
            insecure=args.insecure,
        )
    )


if __name__ == "__main__":
    main()
