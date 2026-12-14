"""
Standalone check of python-ms-core's public methods against REAL Azure.

    python src/example.py

Configured only by the variables already in the repo's .env:
    STORAGECONNECTION, QUEUECONNECTION        read by core
    LOGGERQUEUE                               logger queue name (core's default: tdei-ms-log)
    CONTAINER_NAME                            storage container to test in
    VALIDATION_REQ_TOPIC / VALIDATION_REQ_SUB topic and subscription
        (or UPLOAD_TOPIC / UPLOAD_SUBSCRIPTION)
    AUTH_PERMISSION_URL (or AUTHURL)          auth service; hosted check skipped when empty

What it touches in Azure:
    storage  uploads, copies, reads and deletes a few small blobs under
             core-example/<run id>/ in CONTAINER_NAME, then checks nothing is left.
    topic    publishes 3 messages and reads them back from the subscription. It does not
             start if the subscription already has waiting messages, so it never consumes
             another service's messages.
    logger   sends add_request/info/debug/warn/error/metric messages to LOGGERQUEUE.
    auth     SimulatedAuthorizer; HostedAuthorizer with random ids (expects False) when
             an auth URL is set.
    models   QueueMessage and PermissionRequest (no Azure calls).

Every check prints PASS, FAIL or SKIP as it runs. Exit code 0 means nothing failed.
"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

import requests
from dotenv import load_dotenv

load_dotenv()  # the repo's .env, found from this script's folder upwards

# Core reads the auth URL from AUTHURL; the services' .env files call it AUTH_PERMISSION_URL.
if not os.environ.get('AUTHURL') and os.environ.get('AUTH_PERMISSION_URL'):
    os.environ['AUTHURL'] = os.environ['AUTH_PERMISSION_URL']

from python_ms_core import Core  # noqa: E402
from python_ms_core.core.auth.models.permission_request import PermissionRequest  # noqa: E402
from python_ms_core.core.queue.models.queue_message import QueueMessage  # noqa: E402

# ----------------------------------------------------------------------------- settings
# Only variables that already exist in the repo's .env.
CONTAINER_NAME = os.environ.get('CONTAINER_NAME', '')
TOPIC_NAME = os.environ.get('VALIDATION_REQ_TOPIC') or os.environ.get('UPLOAD_TOPIC', '')
SUBSCRIPTION_NAME = os.environ.get('VALIDATION_REQ_SUB') or os.environ.get('UPLOAD_SUBSCRIPTION', '')

# Fixed test values.
MESSAGE_COUNT = 3
TOPIC_TIMEOUT_SECONDS = 120
FULL_LISTING = True            # also list the WHOLE container (the pre-0.0.27 lookup); slow on big containers
LOOKUP_BUDGET_SECONDS = 2.0    # issue 4789: finding and downloading a small input file takes under 2s
SPEED_COMPARISON_MIN_BLOBS = 5000   # one Azure listing page; below this old and new lookups cost about the same

PASS, FAIL, SKIP = 'PASS', 'FAIL', 'SKIP'
results = []   # (group, name, status, detail)


# ----------------------------------------------------------------------------- helpers

def record(group, name, status, detail=''):
    results.append((group, name, status, str(detail)))
    print(f'  [{status}] {group}: {name}' + (f'  ({detail})' if detail else ''), flush=True)
    return status == PASS


def check(group, name, condition, detail=''):
    return record(group, name, PASS if condition else FAIL, detail)


def describe_error(error):
    # Core errors carry status_code/message; SDK and network errors may not.
    status = getattr(error, 'status_code', None)
    message = getattr(error, 'message', None) or str(error) or type(error).__name__
    message = str(message).splitlines()[0]
    return f'{type(error).__name__}: {message}' + (f' (status {status})' if status else '')


def attempt(group, name, fn, *args, **kwargs):
    """Call fn and return its result; on an exception record FAIL and return None."""
    try:
        return fn(*args, **kwargs)
    except Exception as error:
        record(group, name, FAIL, describe_error(error))
        return None


def section(title):
    print(f'\n== {title} ==', flush=True)


# ----------------------------------------------------------------------------- models

def check_models():
    section('models (no Azure)')
    g = 'models'
    payload = {'messageId': 'm-1', 'messageType': 'core-example', 'message': 'hello', 'data': {'a': 1}}
    try:
        from_dict = QueueMessage.data_from(payload)
        check(g, 'QueueMessage.data_from(dict)', from_dict.messageId == 'm-1' and from_dict.data == {'a': 1})
        check(g, 'QueueMessage.data_from(json string)',
              QueueMessage.data_from(json.dumps(payload)).messageType == 'core-example')
        as_dict = QueueMessage.to_dict(from_dict)
        check(g, 'QueueMessage.to_dict', as_dict['message'] == 'hello' and as_dict['data'] == {'a': 1})

        message = QueueMessage.data_from(payload)
        message.empty()
        check(g, 'QueueMessage.add', message.add({'n': 1}) and message.add({'n': 2}) and not message.add(None))
        check(g, 'QueueMessage.get_items', message.get_items() == [{'n': 2}, {'n': 1}])
        message.remove()
        check(g, 'QueueMessage.remove', message.get_items() == [{'n': 2}])
        message.send()
        check(g, 'QueueMessage.send (clears the local list)', message.get_items() == [])
        message.add({'n': 3})
        message.empty()
        check(g, 'QueueMessage.empty', message.get_items() == [])

        request = PermissionRequest(user_id='u-1', project_group_id='pg-1', permissions=['poc'], should_satisfy_all=True)
        check(g, 'PermissionRequest properties',
              (request.user_id, request.project_group_id, request.permissions, request.should_satisfy_all)
              == ('u-1', 'pg-1', ['poc'], True))
        request.user_id, request.project_group_id = 'u-2', 'pg-2'
        request.permissions, request.should_satisfy_all = ['a', 'b'], False
        check(g, 'PermissionRequest setters',
              (request.user_id, request.project_group_id, request.permissions, request.should_satisfy_all)
              == ('u-2', 'pg-2', ['a', 'b'], False))
        check(g, 'PermissionRequest.get_search_params', request.get_search_params() == {
            'userId': 'u-2', 'projectGroupId': 'pg-2', 'affirmative': 'false', 'roles': ['a', 'b']})
    except Exception as error:
        record(g, 'models finished without an unexpected error', FAIL, describe_error(error))


# ----------------------------------------------------------------------------- storage

def check_storage(core, container_name):
    section(f'storage (container {container_name!r})')
    g = 'storage'
    client = attempt(g, 'Core.get_storage_client', core.get_storage_client)
    if client is None:
        return
    check(g, 'Core.get_storage_client', True, type(client).__name__)
    container = attempt(g, 'StorageClient.get_container', client.get_container, container_name=container_name)
    if container is None:
        return
    check(g, 'StorageClient.get_container', container.name == container_name, container_name)

    run_prefix = f'core-example/{uuid.uuid4().hex[:12]}/'
    # Names the services really see: plain, with a space, and with a literal '%'.
    names = ['plain.txt', 'with space.txt', '100% done.txt']
    uploaded = {}            # blob name -> (content, remote url)
    to_delete = []
    try:
        for short_name in names:
            blob_name = run_prefix + short_name
            content = f'python-ms-core example {short_name} {time.time()}'
            test_file = attempt(g, f'StorageContainer.create_file {short_name!r}', container.create_file, blob_name)
            if test_file is None:
                continue
            to_delete.append(blob_name)
            try:
                test_file.upload(content.encode('utf-8'))   # returns None; success shows in get_remote_url
            except Exception as error:
                record(g, f'FileEntity.upload {short_name!r}', FAIL, describe_error(error))
                continue
            if test_file.get_remote_url():
                uploaded[blob_name] = (content, test_file.get_remote_url())
        check(g, 'StorageContainer.create_file', len(to_delete) == len(names))
        check(g, 'FileEntity.upload + FileEntity.get_remote_url', len(uploaded) == len(names), run_prefix)
        if not uploaded:
            return

        listed = attempt(g, 'StorageContainer.list_files(name_starts_with)',
                         container.list_files, name_starts_with=run_prefix)
        if listed is not None:
            check(g, 'StorageContainer.list_files(name_starts_with)',
                  sorted(f.file_path for f in listed) == sorted(uploaded), f'{len(listed)} listed')
        if FULL_LISTING:
            started = time.perf_counter()
            everything = attempt(g, 'StorageContainer.list_files()', container.list_files)
            listing_seconds = time.perf_counter() - started
            if everything is not None:
                check(g, 'StorageContainer.list_files() (whole container)',
                      set(uploaded) <= {f.file_path for f in everything},
                      f'{len(everything)} blobs in {listing_seconds:.2f}s')
                compare_old_and_new_lookup(client, container_name, everything, listing_seconds, uploaded)
        else:
            record(g, 'StorageContainer.list_files() (whole container)', SKIP, 'FULL_LISTING = False')
            record(g, 'old vs new file lookup', SKIP, 'needs FULL_LISTING = True')

        first_name = next(iter(uploaded))
        first_content, first_url = uploaded[first_name]
        by_name = attempt(g, 'StorageClient.get_file', client.get_file, container_name, first_name)
        if by_name is not None:
            check(g, 'StorageClient.get_file', by_name.file_path == first_name)
            check(g, 'FileEntity.get_stream',
                  attempt(g, 'FileEntity.get_stream', by_name.get_stream) == first_content.encode('utf-8'))
            check(g, 'FileEntity.get_body_text',
                  attempt(g, 'FileEntity.get_body_text', by_name.get_body_text) == first_content)

        # get_file_from_url with the URL as storage returns it (encoded) and as the
        # validators pass it (unquoted), for each name, plus a missing blob. Timed.
        for blob_name, (content, remote_url) in uploaded.items():
            for label, url in (('encoded url', remote_url), ('unquoted url', urllib.parse.unquote(remote_url))):
                name = f'StorageClient.get_file_from_url + download, {label}: {blob_name.rsplit("/", 1)[1]!r}'
                started = time.perf_counter()
                found = attempt(g, name, client.get_file_from_url, container_name, url)
                if found is None:
                    continue
                body = attempt(g, name, found.get_stream) if found.file_path else b''
                elapsed = time.perf_counter() - started
                check(g, name, found.file_path == blob_name and body == content.encode('utf-8'),
                      f'{elapsed:.3f}s, file_path={found.file_path!r}')
                check(g, f'{name} under {LOOKUP_BUDGET_SECONDS}s', elapsed < LOOKUP_BUDGET_SECONDS, f'{elapsed:.3f}s')
        missing_url = f'{first_url.rsplit("/", 1)[0]}/does-not-exist-{uuid.uuid4().hex}.zip'
        started = time.perf_counter()
        missing = attempt(g, 'StorageClient.get_file_from_url (missing blob)',
                          client.get_file_from_url, container_name, missing_url)
        if missing is not None:
            check(g, 'StorageClient.get_file_from_url (missing blob -> empty file_path)', not missing.file_path,
                  f'{time.perf_counter() - started:.3f}s')

        sas_url = attempt(g, 'StorageClient.get_sas_url', client.get_sas_url, container_name, first_name, expiry_hours=1)
        if sas_url:
            response = attempt(g, 'StorageClient.get_sas_url (download)', requests.get, sas_url, timeout=30)
            if response is not None:
                check(g, 'StorageClient.get_sas_url (URL downloads the blob)',
                      response.status_code == 200 and response.text == first_content, f'HTTP {response.status_code}')

        info = attempt(g, 'StorageClient.get_container_info', client.get_container_info, first_url)
        if info is not None:
            check(g, 'StorageClient.get_container_info', tuple(info) == (container_name, first_name), str(info))

        clone_name = f'{run_prefix}clone-of-plain.txt'
        destination = attempt(g, 'StorageClient.clone_file', client.clone_file, first_url, container_name, clone_name)
        if destination is not None:
            to_delete.append(clone_name)
            status = wait_for_copy(destination)
            cloned = client.get_file(container_name, clone_name).get_body_text() if status == 'success' else None
            check(g, 'StorageClient.clone_file', status == 'success' and cloned == first_content, f'copy {status}')
    finally:
        failures = 0
        for blob_name in to_delete:
            try:
                # get_file holds a real blob client; files from create_file hold the container client.
                client.get_file(container_name, blob_name).delete_file()
            except Exception as error:
                failures += 1
                print(f'  [WARN] could not delete {blob_name}: {describe_error(error)}')
        if to_delete:
            remaining = attempt(g, 'StorageContainer.list_files (after clean up)',
                                container.list_files, name_starts_with=run_prefix)
            if remaining is not None:
                check(g, 'FileEntity.delete_file (all test blobs removed)', failures == 0 and not remaining,
                      f'{len(remaining)} left under {run_prefix}')


def compare_old_and_new_lookup(client, container_name, everything, listing_seconds, uploaded):
    """
    Find and download the same file the 0.0.25/0.0.26 way (list the whole container, then
    match the name) and the 0.0.27 way (get_file_from_url). Both must return the file's
    content, and the new way must be faster. Reuses the listing already made, so the
    container is listed only once.
    """
    g = 'storage'
    blob_name = next(iter(uploaded))
    content, remote_url = uploaded[blob_name]
    path = '/'.join(urllib.parse.unquote(remote_url).split('/')[4:])   # same path parsing as core

    started = time.perf_counter()
    match = next((f for f in everything if f.file_path == path), None)
    old_body = match.get_stream() if match is not None else None
    old_seconds = listing_seconds + (time.perf_counter() - started)

    started = time.perf_counter()
    found = attempt(g, 'old vs new file lookup', client.get_file_from_url, container_name, remote_url)
    new_body = found.get_stream() if found is not None and found.file_path else None
    new_seconds = time.perf_counter() - started

    expected = content.encode('utf-8')
    timings = (f'old: list {len(everything)} blobs + match + download {old_seconds:.2f}s; '
               f'new: get_file_from_url + download {new_seconds:.3f}s')
    if new_seconds > 0:
        timings += f'; new is {old_seconds / new_seconds:.1f}x the speed of old'
    same_file = old_body == expected and new_body == expected
    if len(everything) >= SPEED_COMPARISON_MIN_BLOBS:
        check(g, 'old vs new file lookup (same file, new is faster)', same_file and new_seconds < old_seconds, timings)
    else:
        # One listing page costs about the same as the new lookup, so speed is not comparable here.
        check(g, 'old vs new file lookup (same file)', same_file,
              f'{timings}; speed not compared: container has under {SPEED_COMPARISON_MIN_BLOBS} blobs')


def wait_for_copy(destination, timeout_seconds=60):
    deadline = time.time() + timeout_seconds
    status = destination.get_blob_properties().copy.status
    while status == 'pending' and time.time() < deadline:
        time.sleep(1)
        status = destination.get_blob_properties().copy.status
    return status


# ----------------------------------------------------------------------------- topic

MARKER_KEY = 'example_marker'
DIRECTORY_KEY = 'example_dir'


def record_topic_message(message):
    # Module-level and file-based: core runs callbacks in a separate process by default
    # (TOPIC_CALLBACK_EXECUTION_MODE=process), so the parent cannot see in-memory state.
    data = message.data if isinstance(getattr(message, 'data', None), dict) else {}
    marker, directory = data.get(MARKER_KEY), data.get(DIRECTORY_KEY)
    if marker and directory and os.path.isdir(directory):
        open(os.path.join(directory, marker), 'w').close()


def waiting_messages(core, topic_name, subscription_name):
    """Messages already waiting in the subscription, or None when it cannot be looked up."""
    try:
        from azure.servicebus.management import ServiceBusAdministrationClient
        admin = ServiceBusAdministrationClient.from_connection_string(core.config.topic().connection_string)
        return admin.get_subscription_runtime_properties(topic_name, subscription_name).active_message_count
    except Exception as error:
        print(f'  [INFO] could not look up {topic_name}/{subscription_name} ({describe_error(error)}); continuing')
        return None


def check_topic(core, topic_name, subscription_name):
    section(f'topic ({topic_name!r} / {subscription_name!r})')
    g = 'topic'
    waiting = waiting_messages(core, topic_name, subscription_name)
    if waiting:
        record(g, 'subscription is empty before the test', FAIL,
               f'{waiting} messages are waiting in {topic_name}/{subscription_name}; not consuming them. '
               'Use a subscription no service reads from, or empty it first')
        return

    publisher = attempt(g, 'Core.get_topic', core.get_topic, topic_name=topic_name)
    if publisher is None:
        return
    check(g, 'Core.get_topic', True, type(publisher).__name__)

    run_id = uuid.uuid4().hex[:12]
    markers = {f'{run_id}-{i}' for i in range(MESSAGE_COUNT)}
    results_dir = tempfile.mkdtemp(prefix='ms-core-example-')

    def seen():
        return set(os.listdir(results_dir)) & markers

    published = 0
    for marker in sorted(markers):
        try:
            publisher.publish(data=QueueMessage.data_from({
                'messageId': marker, 'messageType': 'core-example', 'message': 'python-ms-core example',
                'data': {MARKER_KEY: marker, DIRECTORY_KEY: results_dir}}))
            published += 1
        except Exception as error:
            record(g, 'Topic.publish', FAIL, describe_error(error))
    check(g, f'Topic.publish ({MESSAGE_COUNT} messages)', published == MESSAGE_COUNT, f'{published}/{MESSAGE_COUNT}')
    if not published:
        return

    # With an empty subscription, subscribe(max_receivable_messages=N) returns by itself
    # once our N messages are processed. Run it in a thread to bound the wait.
    errors = []

    def listen():
        try:
            subscriber = core.get_topic(topic_name=topic_name, max_concurrent_messages=1)
            subscriber.subscribe(subscription=subscription_name, callback=record_topic_message,
                                 max_receivable_messages=published)
        except Exception as error:
            errors.append(describe_error(error))

    listener = threading.Thread(target=listen, name='ms-core-example-subscribe', daemon=True)
    listener.start()
    listener.join(TOPIC_TIMEOUT_SECONDS)
    received = len(seen())
    detail = f'{received}/{published} within {TOPIC_TIMEOUT_SECONDS}s'
    if listener.is_alive():
        detail += '; subscribe() is still waiting'
    if errors:
        detail += f'; {errors[0]}'
    check(g, f'Topic.subscribe (max_receivable_messages={published})',
          received == published and not errors and not listener.is_alive(), detail)

    if not listener.is_alive():
        for marker in seen():
            os.remove(os.path.join(results_dir, marker))
        os.rmdir(results_dir)


# ----------------------------------------------------------------------------- logger

def check_logger(core):
    g = 'logger'
    queue_name = getattr(core.config, 'queue_name', '') or ''
    if any(marker in queue_name for marker in ('Endpoint=', 'SharedAccessKey', ';')):
        # Never print it: this is a connection string (with its key), not a queue name.
        section('logger (queue name hidden)')
        record(g, 'LOGGERQUEUE is a queue name', FAIL,
               'LOGGERQUEUE holds a connection string; it must be just the queue name, e.g. tdei-ms-log')
        return
    section(f'logger (queue {queue_name!r})')

    # A send to a missing queue fails with an unhelpful "amqp:client-error", so look the
    # queue up first when the connection is allowed to (needs Manage rights).
    try:
        from azure.core.exceptions import ResourceNotFoundError
        from azure.servicebus.management import ServiceBusAdministrationClient
        admin = ServiceBusAdministrationClient.from_connection_string(core.config.logger().connection_string)
        try:
            admin.get_queue(queue_name)
        except ResourceNotFoundError:
            record(g, 'logger queue exists', FAIL, f'queue {queue_name!r} does not exist in this Service Bus '
                                                   'namespace; create it or set LOGGERQUEUE to an existing queue')
            return
    except Exception as error:
        print(f'  [INFO] could not look up queue {queue_name!r} ({describe_error(error)}); sending anyway')

    log = attempt(g, 'Core.get_logger', core.get_logger)
    if log is None:
        return
    check(g, 'Core.get_logger', True, type(log).__name__)
    run_id = uuid.uuid4().hex[:12]
    calls = [
        ('Logger.add_request', lambda: log.add_request({'source': 'python-ms-core example', 'run': run_id})),
        ('Logger.info', lambda: log.info(f'core-example info {run_id}')),
        ('Logger.debug', lambda: log.debug(f'core-example debug {run_id}')),
        ('Logger.warn', lambda: log.warn(f'core-example warn {run_id}')),
        ('Logger.error', lambda: log.error(f'core-example error {run_id} (test message, not a real error)')),
        ('Logger.record_metric', lambda: log.record_metric(name='core-example', value=run_id)),
    ]
    for name, call in calls:
        try:
            call()
            check(g, name, True, 'sent')
        except Exception as error:
            record(g, name, FAIL, describe_error(error))


# ----------------------------------------------------------------------------- auth

def check_auth(core):
    section('auth')
    g = 'auth'
    simulated = attempt(g, 'Core.get_authorizer(Simulated)', core.get_authorizer, config={'provider': 'Simulated'})
    if simulated is not None:
        yes = PermissionRequest(user_id='u', project_group_id='pg', permissions=['poc'], should_satisfy_all=True)
        no = PermissionRequest(user_id='u', project_group_id='pg', permissions=['poc'], should_satisfy_all=False)
        check(g, 'SimulatedAuthorizer.has_permission',
              simulated.has_permission(yes) is True and simulated.has_permission(no) is False)

    default = attempt(g, 'Core.get_authorizer()', core.get_authorizer)
    if default is not None:
        check(g, 'Core.get_authorizer()', True, type(default).__name__)

    auth_url = getattr(core.config, 'auth_url', None)
    if not auth_url:
        record(g, 'HostedAuthorizer.has_permission', SKIP, 'AUTH_PERMISSION_URL is empty in .env')
        return
    hosted = attempt(g, 'Core.get_authorizer(Hosted)', core.get_authorizer,
                     config={'provider': 'Hosted', 'api_url': auth_url})
    if hosted is None:
        return
    check(g, 'Core.get_authorizer(Hosted)', type(hosted).__name__ == 'HostedAuthorizer')

    # Random user and project group: the service should answer "no permission".
    request = PermissionRequest(user_id=str(uuid.uuid4()), project_group_id=str(uuid.uuid4()),
                                permissions=['poc'], should_satisfy_all=False)
    response = attempt(g, 'HostedAuthorizer.has_permission', hosted.has_permission, request_params=request)
    if response is not None:
        check(g, 'HostedAuthorizer.has_permission (unknown user -> False)', response is False, f'response={response!r}')


# ----------------------------------------------------------------------------- main

def main():
    missing = [name for name, value in (('STORAGECONNECTION', os.environ.get('STORAGECONNECTION')),
                                        ('QUEUECONNECTION', os.environ.get('QUEUECONNECTION')),
                                        ('CONTAINER_NAME', CONTAINER_NAME),
                                        ('VALIDATION_REQ_TOPIC (or UPLOAD_TOPIC)', TOPIC_NAME),
                                        ('VALIDATION_REQ_SUB (or UPLOAD_SUBSCRIPTION)', SUBSCRIPTION_NAME))
               if not value]
    if missing:
        print(__doc__)
        print(f'error: these are empty or missing in .env: {", ".join(missing)}')
        return 2

    print(f'python-ms-core version: {Core.__version__}')
    core = Core()

    check_models()
    check_storage(core, CONTAINER_NAME)
    check_topic(core, TOPIC_NAME, SUBSCRIPTION_NAME)
    check_logger(core)
    check_auth(core)

    failed = [r for r in results if r[2] == FAIL]
    skipped = [r for r in results if r[2] == SKIP]
    passed = len(results) - len(failed) - len(skipped)
    print(f'\n{passed} passed, {len(failed)} failed, {len(skipped)} skipped')
    for group, name, status, detail in failed + skipped:
        print(f'  [{status}] {group}: {name}' + (f'  ({detail})' if detail else ''))
    return 1 if failed else 0


if __name__ == '__main__':
    exit_code = main()
    sys.stdout.flush()
    # If the topic check timed out, its subscribe() thread is still waiting; exit hard.
    os._exit(exit_code)
