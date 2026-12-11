import json
import logging
import os

from django.conf import settings
from django.http import Http404, StreamingHttpResponse
from wsgiref.util import FileWrapper

from rest_framework.views import APIView
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response
from rest_framework.exceptions import ParseError
from rest_framework import status
from rest_framework.authentication import BasicAuthentication
from django.contrib.auth.models import User

from .params import first_present, parse_bool
from .permissions import IsServiceAccount
from django.core.files.storage import FileSystemStorage

# edx imports
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from cms.djangoapps.contentstore.views.course import create_new_course_in_store
from cms.djangoapps.contentstore.utils import delete_course
from xmodule.modulestore.exceptions import DuplicateCourseError, ItemNotFoundError
from xmodule.modulestore import ModuleStoreEnum
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey

from common.djangoapps.course_modes.models import CourseMode
from lms.djangoapps.certificates.models import CertificateGenerationCourseSetting
from lti_consumer.models import CourseAllowPIISharingInLTIFlag
from xmodule.modulestore.django import modulestore
from opaque_keys.edx.locator import LibraryLocator
from storages.backends.s3boto3 import S3Boto3Storage
from cms.djangoapps.contentstore.storage import course_import_export_storage
from cms.djangoapps.contentstore.tasks import CourseExportTask, export_olx
from cms.djangoapps.contentstore.utils import load_services_for_studio, reverse_course_url, reverse_library_url
from user_tasks.models import UserTaskArtifact, UserTaskStatus
from user_tasks.conf import settings as user_tasks_settings
from xblock.django.request import django_to_webob_request, webob_to_django_response
from cms.djangoapps.contentstore.views.transcripts_ajax import upload_transcripts

log = logging.getLogger(__name__)
STATUS_FILTERS = user_tasks_settings.USER_TASKS_STATUS_FILTERS

USERNAME = 'admin' # the user who will be associated with new courses

# Names glados and this plugin have used for "self-generated certificates on".
# glados sends "certificate" to course creation. The toggle endpoint also takes "enabled".
CERTIFICATE_FLAG_KEYS = ("certificate_enabled", "certificate")


def set_self_generation(course_key, enabled):
    """
    Turn self-generated certificates on or off for a course.

    CertificateGenerationCourseSetting has no unique key on course_key, so a course can have
    several rows. edx-platform reads the newest one. Its set_self_generation_enabled_for_course
    uses update_or_create, which raises MultipleObjectsReturned on a course with two rows.
    This sets every row, and makes one if there is none.
    """
    rows = CertificateGenerationCourseSetting.objects.filter(course_key=course_key)
    if not rows.update(self_generation_enabled=enabled):
        CertificateGenerationCourseSetting.objects.create(course_key=course_key, self_generation_enabled=enabled)


class CourseView(APIView):

    authentication_classes = [BasicAuthentication]
    permission_classes = [IsServiceAccount]

    def delete(self, request, course_key_string):
        course_key = CourseKey.from_string(course_key_string)
        log.info('DELETING {}'.format(course_key))
        delete_course(course_key, ModuleStoreEnum.UserID.mgmt_command)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def post(self, request, course_key_string):
        course_key = CourseKey.from_string(course_key_string)
        # Create the course
        try:
            user = User.objects.get(username=USERNAME)
            course_name = request.data.get("name", "Empty")

            # No flag means certificates on. Callers that never send it get certificates.
            raw = first_present(request.data, CERTIFICATE_FLAG_KEYS)
            certificate_enabled = True if raw is None else parse_bool(raw)
            if certificate_enabled is None:
                raise ParseError("certificate must be true or false.")

            fields = {"display_name": course_name}
            new_course = create_new_course_in_store(
                "split",
                user,
                course_key.org,
                course_key.course,
                course_key.run,
                fields
            )
            msg = u"Created {}".format(new_course.id)
            log.info(msg)
            self.finalize_course(course_key, certificate_enabled)
            return Response({'detail': msg})
        except DuplicateCourseError:
            msg = u"Course already exists for {}, {}, {}".format(course_key.org, course_key.course, course_key.run)
            log.warning(msg)
            raise ParseError(msg)

    def finalize_course(self, course_key, certificate_enabled):
        log.info('Adding honor course mode')
        CourseMode.objects.get_or_create(
            course_id=course_key,
            mode_slug=CourseMode.HONOR,
            defaults={"mode_display_name": "Honor"},
        )
        log.info('Setting self generated certificates to {}'.format(certificate_enabled))
        set_self_generation(course_key, certificate_enabled)
        log.info('Enabling LTI fields')
        CourseAllowPIISharingInLTIFlag.objects.get_or_create(
            course_id=course_key,
            enabled=True
        )
        log.info('Finalized course {}'.format(str(course_key)))

def set_visibility(course_key, visibility):
    try:
        course = CourseOverview.get_from_id(course_key)
    except CourseOverview.DoesNotExist:
        raise Http404

    log.info('setting catalog visibility for {} to {}"'.format(course_key, visibility))
    course.catalog_visibility = visibility
    course.save()

@api_view(['POST'])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def set_certificate_settings(request, course_key_string):
    """
    Turn self-generated certificates on or off for a course.

    POST /sn-api/courses/<course_key>/certificate/settings/
    Body: {"enabled": true} or {"enabled": "false"}. "certificate" and "certificate_enabled" work too.
    """
    try:
        course_key = CourseKey.from_string(course_key_string)
    except InvalidKeyError:
        return Response({"detail": "Invalid course key."}, status=status.HTTP_400_BAD_REQUEST)

    enabled = parse_bool(first_present(request.data, ("enabled",) + CERTIFICATE_FLAG_KEYS))
    if enabled is None:
        return Response({"detail": "Body must include 'enabled' set to true or false."},
                        status=status.HTTP_400_BAD_REQUEST)

    set_self_generation(course_key, enabled)
    log.info('Self generated certificates for {} set to {}'.format(course_key, enabled))
    return Response({'course_key': str(course_key), 'enabled': enabled})

@api_view(['POST'])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def hide(request, course_key_string):
    course_key = CourseKey.from_string(course_key_string)
    set_visibility(course_key, "none")
    return Response({'detail': "{} - catalog visibility set to 'none'".format(course_key)})

@api_view(['POST'])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def show(request, course_key_string):
    course_key = CourseKey.from_string(course_key_string)
    set_visibility(course_key, "both")
    return Response({'detail': "{} - catalog visibility set to 'both'".format(course_key)})

@api_view(['POST'])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def export(request, course_key_string):
    """
    Trigger the async export job
    https://github.com/edx/edx-platform/blob/open-release/juniper.master/cms/djangoapps/contentstore/views/import_export.py#L290

    POST /sn-api/courses/<course_key>/export/
    """
    course_key = CourseKey.from_string(course_key_string)
    if isinstance(course_key, LibraryLocator):
        courselike_module = modulestore().get_library(course_key)
        context = {
            'context_library': courselike_module,
            'courselike_home_url': reverse_library_url("library_handler", course_key),
            'library': True
        }
    else:
        courselike_module = modulestore().get_course(course_key)
        if courselike_module is None:
            raise Http404
        context = {
            'context_course': courselike_module,
            'courselike_home_url': reverse_course_url("course_handler", course_key),
            'library': False
        }
    context['status_url'] = reverse_course_url('export_status_handler', course_key)

    export_olx.delay(request.user.id, course_key_string, request.LANGUAGE_CODE)
    return Response({'ExportStatus': 1})

@api_view(['GET'])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def export_status(request, course_key_string, filename=None):
    """
    Get export job status
    https://github.com/edx/edx-platform/blob/open-release/juniper.master/cms/djangoapps/contentstore/views/import_export.py#L343

    GET /sn-api/courses/<course_key>/export_status/
    """
    course_key = CourseKey.from_string(course_key_string)

    # The task status record is authoritative once it's been created
    task_status = _latest_task_status(request, course_key_string, export_status)
    output_url = None
    error = None
    if task_status is None:
        # The task hasn't been initialized yet; did we store info in the session already?
        try:
            session_status = request.session["export_status"]
            status = session_status[course_key_string]
        except KeyError:
            status = 0
    elif task_status.state == UserTaskStatus.SUCCEEDED:
        status = 3
        artifact = UserTaskArtifact.objects.get(status=task_status, name='Output')
        if isinstance(artifact.file.storage, FileSystemStorage):
            output_url = reverse_course_url('export_output_handler', course_key)
        elif isinstance(artifact.file.storage, S3Boto3Storage):
            output_url = artifact.file.storage.url(artifact.file.name)
        else:
            output_url = artifact.file.storage.url(artifact.file.name)
    elif task_status.state in (UserTaskStatus.FAILED, UserTaskStatus.CANCELED):
        status = max(-(task_status.completed_steps + 1), -2)
        errors = UserTaskArtifact.objects.filter(status=task_status, name='Error')
        if errors:
            error = errors[0].text
            try:
                error = json.loads(error)
            except ValueError:
                # Wasn't JSON, just use the value as a string
                pass
    else:
        status = min(task_status.completed_steps + 1, 2)

    response = {"ExportStatus": status}
    if output_url:
        response['ExportOutput'] = output_url
    elif error:
        response['ExportError'] = error

    return Response(response)

@api_view(['GET'])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def export_output(request, course_key_string):
    """
    Download the exported archive
    https://github.com/edx/edx-platform/blob/open-release/juniper.master/cms/djangoapps/contentstore/views/import_export.py#L412

    GET /sn-api/courses/<course_key>/export_output/
    """
    task_status = _latest_task_status(request, course_key_string, export_output)
    if task_status and task_status.state == UserTaskStatus.SUCCEEDED:
        artifact = None
        try:
            artifact = UserTaskArtifact.objects.get(status=task_status, name='Output')
            tarball = course_import_export_storage.open(artifact.file.name)
            return send_tarball(tarball, artifact.file.storage.size(artifact.file.name))
        except UserTaskArtifact.DoesNotExist:
            raise Http404
        finally:
            if artifact:
                artifact.file.close()
    else:
        raise Http404

def _latest_task_status(request, course_key_string, view_func=None):
    """
    Get the most recent export status update for the specified course/library
    key.
    """
    args = {u'course_key_string': course_key_string}
    name = CourseExportTask.generate_name(args)
    task_status = UserTaskStatus.objects.filter(name=name)
    for status_filter in STATUS_FILTERS:
        task_status = status_filter().filter_queryset(request, task_status, view_func)
    return task_status.order_by(u'-created').first()

def send_tarball(tarball, size):
    """
    Renders a tarball to response, for use when sending a tar.gz file to the user.
    """
    wrapper = FileWrapper(tarball, settings.COURSE_EXPORT_DOWNLOAD_CHUNK_SIZE)
    response = StreamingHttpResponse(wrapper, content_type='application/x-tgz')
    response['Content-Disposition'] = u'attachment; filename=%s' % os.path.basename(tarball.name)
    response['Content-Length'] = size
    return response

def _available_translations(video_block):
    """
    Language codes the video already has a transcript file for.

    Redwood's VideoBlock answers this itself. From Verawood neither video block has the
    method (the built-in one or the xblocks-contrib one that USE_EXTRACTED_VIDEO_BLOCK
    picks). The answer comes from the video_config runtime service, which
    load_services_for_studio adds.
    """
    transcripts = video_block.get_transcripts_info()
    if hasattr(video_block, 'available_translations'):
        return video_block.available_translations(transcripts, verify_assets=True)
    video_config = video_block.runtime.service(video_block, 'video_config')
    return video_config.available_translations(video_block, transcripts, verify_assets=True)


def _save_with_metadata(video_block, user):
    """
    Does what VideoBlock.save_with_metadata does, on any release.

    The method takes the user on Redwood and the user id on Verawood. Both bodies are
    these two lines, and update_item wants the id as the editor.
    """
    video_block.save()
    video_block.runtime.modulestore.update_item(video_block, user.id)


@api_view(["POST", "DELETE"])
@authentication_classes([BasicAuthentication])
@permission_classes([IsServiceAccount])
def studio_transcript(request, course_key_string, usage_key_string):
    """
    Upload a transcript for a video in Studio. Refer to the link below for expected parameters.
    see: https://github.com/openedx/edx-platform/blob/d4f3c373269b212471a3d1bc38db5117c872efb5/xmodule/video_block/video_handlers.py#L471

    POST /sn-api/courses/<course_key>/xblock/<xblock_id>/handler/studio_transcript/translation/
    """
    usage_key = UsageKey.from_string(usage_key_string)
    try:
        descriptor = modulestore().get_item(usage_key)
    except ItemNotFoundError:
        raise Http404
    user = User.objects.get(username=USERNAME)
    # Studio does this before it runs any block handler. Without it the block has no
    # video_config service, and on Verawood studio_transcript answers with an error.
    load_services_for_studio(descriptor.runtime, user)

    # no subtitles yet, handle the default case
    if _available_translations(descriptor) == []:
        if 'file' not in request.FILES:
            return Response({'detail': 'A transcript file is required.'}, status=status.HTTP_400_BAD_REQUEST)
        request.POST._mutable = True
        request.POST['locator'] = usage_key_string
        request.POST['edx_video_id'] = descriptor.edx_video_id
        request.POST._mutable = False
        request.FILES['transcript-file'] = request.FILES['file']

        descriptor.download_track = True
        _save_with_metadata(descriptor, user)

        result = upload_transcripts(request)
        modulestore().publish(descriptor.location, user.id)
        return result

    request.POST._mutable = True
    request.POST['edx_video_id'] = descriptor.edx_video_id
    request.POST._mutable = False
    req = django_to_webob_request(request)
    resp = descriptor.studio_transcript(req, "translation")
    descriptor.download_track = True
    _save_with_metadata(descriptor, user)
    modulestore().publish(descriptor.location, user.id)
    return webob_to_django_response(resp)
