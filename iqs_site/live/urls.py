from django.urls import path
from . import views

app_name = "live"

urlpatterns = [
    path('', views.live_landing, name='landing'),
    path('api/leaderboard.json', views.live_leaderboard_json, name='api_leaderboard'),
    path('api/hook_leaders', views.live_hook_leaders, name='api_hook_leaders'),
    path('api/durability_leaders', views.live_durability_leaders, name='api_durability_leaders'),
    path('api/runs.json', views.live_runs_json, name='api_runs'),
    path('api/techin.json', views.live_techin_json, name='api_techin'),
    path('api/health', views.live_health, name='api_health'),
    path('api/state', views.live_state, name='api_state'),
    path('api/state/action', views.live_state_action, name='api_state_action'),
    path('api/state/runs', views.live_state_runs, name='api_state_runs'),
    path('api/devices', views.live_devices, name='api_devices'),
    path('api/scenes', views.live_scenes, name='api_scenes'),
    path('api/scenes/change', views.live_scene_change, name='api_scene_change'),
    path('api/scenes/rule', views.live_scene_rule, name='api_scene_rule'),
    path('sensors', views.sensors, name='sensors'),
    path('scenes', views.scenes_page, name='scenes'),
    path('control', views.run_control, name='run_control'),
    path('pull', views.live_pull, name='pull'),
    path('maneuverability', views.live_maneuverability, name='maneuverability'),
    path('durability', views.live_durability, name='durability'),
    path('overlay', views.overlay, name="pull_overlay"),
    path('check', views.pre_event_check, name='check'),
    path('monitor', views.live_monitor, name="monitor"),
    path('overlay/producer', views.overlay_producer, name="overlay_producer"),
    path('producer/pull', views.producer_pull, name="producer_pull"),
    path('producer/pull/send', views.producer_pull_send, name="producer_pull_send"),
    path('announcer/pull', views.announcer_pull, name="announcer_pull"),
    path('announcer/maneuverability', views.announcer_maneuverability, name="announcer_maneuverability"),
    path('announcer/durability', views.announcer_durability, name="announcer_durability"),
    path('overlay/scenes/', views.overlay_scene_list, name="overlay_scene_list"),
    path('overlay/scenes/<int:scene_id>/editor/', views.overlay_scene_editor, name="overlay_scene_editor"),
    path('overlay/scenes/<int:scene_id>/save/', views.overlay_scene_save, name="overlay_scene_save"),
]
