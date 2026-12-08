"""URL configuration for the Spotter routing API."""
from django.urls import path

from . import views

urlpatterns = [
    path('', views.index),
    path('api/health', views.health),
    path('api/geocode', views.geocode),
    path('api/routes', views.plan_routes),
    path('api/heatmap', views.corridor_heatmap),
]
