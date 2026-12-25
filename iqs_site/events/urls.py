from django.urls import path
from . import views
from . import manage_views

app_name = "events"

urlpatterns = [
    path("", views.landing, name="landing"),
    path("events/", views.event_list, name="event_list"),
    path("events/manage/enrollment/", manage_views.manage_enrollment_list, name="manage_enrollment_list"),
    path("events/manage/enrollment/<int:event_id>/", manage_views.manage_enrollment, name="manage_enrollment"),
    path("events/<int:event_id>/", views.event_detail, name="event_detail"),
    path("teams/", views.team_list, name="team_list"),
    path("teams/<int:team_id>/", views.team_detail_page, name="team_detail"),
    path("teams/<str:team_name>/", views.team_name_redirect, name="team_name_redirect"),
    path("team-event/<int:event_id>/<int:team_id>/upload-photo/", views.upload_team_photo, name="upload_team_photo"),
    path("pulls/<int:pull_id>/", views.pull_detail, name="pull_detail"),  # stub for Charts/Data link
    path("pulls/export/", views.pull_export, name="pull_export"),
    path("pulls/export/jobs/<int:job_id>/status/", views.pull_export_job_status, name="pull_export_job_status"),
    path("tractors/", views.tractor_list, name="tractor_list"),
    path("tractors/<int:tractor_id>", views.tractor_detail, name="tractor_detail"),
    path("privacy/", views.privacy, name="privacy"),
    path("contribute/", views.contribute, name="contribute"),
    path("contribute/upload-score-sheet/", views.upload_score_sheet, name="upload_score_sheet"),
    path("contribute/score-sheets/", views.score_sheet_list, name="score_sheet_list"),
    path("contribute/score-sheets/<int:submission_id>/download/", views.score_sheet_download, name="score_sheet_download"),
    path("team-event/<int:event_id>/<int:team_id>/", views.team_event_detail, name="team_event_detail"),
    path("health/", views.health, name="health"),
    path("durability/event/<int:event_id>/",views.durability_event_results,name="durability_event_results"),
    path("durability/runs/<int:run_id>/", views.durability_run_detail, name="durability_run_detail"),
    path("maneuverability/runs/<int:run_id>/", views.maneuverability_run_detail, name="maneuverability_run_detail"),
    path("teams/<int:team_id>/edit/", views.team_profile_edit, name="team_profile_edit"),
    path("tractor/<int:tractor_id>/edit/", views.tractor_profile_edit, name="tractor_profile_edit"),
    path("pulls/<int:pull_id>/upload-photo/", views.upload_pull_photo, name="upload_pull_photo"),
    path("durability/runs/<int:run_id>/upload-photo/", views.upload_durability_photo, name="upload_durability_photo"),
    path("maneuverability/runs/<int:run_id>/upload-photo/", views.upload_maneuverability_photo, name="upload_maneuverability_photo"),
    path("photo_all",views.all_photos,name="photos"),
    path("contribute/upload-photo/", views.photo_upload, name="photo_upload"),
    path("contribute/upload-photo/targets/", views.photo_upload_targets, name="photo_upload_targets"),
    path("team-event/<int:event_id>/<int:team_id>/edit/", views.team_event_edit, name="team_event_edit"),
    path("team-event/<int:event_id>/<int:team_id>/upload-report/", views.upload_report, name="upload_report"),
    path("events/<int:event_id>/scores/", views.event_scores, name="event_scores"),
    path("events/<int:event_id>/scores/<int:category_id>/", views.event_category_breakdown, name="event_category_breakdown"),
    path("teams/<int:team_id>/scores/", views.team_score_history, name="team_score_history"),
    path("scores/categories/<int:category_id>/", views.category_leaderboard, name="category_leaderboard"),
]
