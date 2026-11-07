"""
URLs for edx_courses_api.
"""
from django.conf import settings
from django.urls import re_path

from .views import CourseView, hide, show, export, export_output, export_status, studio_transcript

urlpatterns = [
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/$', CourseView.as_view(), name='course'),
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/hide/$', hide, name='hide_course'),
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/show/$', show, name='show_course'),
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/export/$', export, name='export'),
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/export_status/$', export_status, name='export_status'),
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/export_output/$', export_output, name='export_output'),
    re_path(fr'^{settings.COURSE_KEY_PATTERN}/xblock/{settings.USAGE_KEY_PATTERN}/handler/studio_transcript/translation/$', studio_transcript, name='studio_transcript'),
]
