from django.urls import path

from supervision.dashboard import DashboardSummaryAPIView
from supervision.export import ProjectExportAPIView
from supervision.report import ProjectAsBuiltReportAPIView
from supervision.views import (
    # AI measurements is turned off: tape measurement is the only reading path.
    # FeatureAiMeasurementView,
    FeatureDecisionListView,
    FeatureDesignRevisionView,
    FeaturePhotoDetailView,
    FeaturePhotosView,
    FeatureTapeMeasurementView,
    TapeFrameView,
    ProjectDecisionListView,
    ProjectFeatureStatusesAPIView,
)

# Included under `api/` in config/urls.py, so these keep the URLs the delivered
# frontend already calls. The legacy single-photo route
# (`features/<id>/upload-photo/`) stays in projects/api/urls.py because it writes
# the deprecated Feature.photo column, which older clients still read.
urlpatterns = [
    path('dashboard/summary/', DashboardSummaryAPIView.as_view()),
    path(
        'projects/<uuid:project_id>/feature-statuses/',
        ProjectFeatureStatusesAPIView.as_view(),
    ),
    path('projects/<uuid:project_id>/export/', ProjectExportAPIView.as_view()),
    # Stage 8: per-layer planned-vs-as-built totals and the BOQ reconciliation
    # the handover review reads. Read-only.
    path(
        'projects/<uuid:project_id>/as-built-report/',
        ProjectAsBuiltReportAPIView.as_view(),
    ),
    # Stage 6: the append-only record of approval-with-deviation. Read only —
    # records are written by the approval path, never by a client.
    path('features/<uuid:feature_id>/decisions/', FeatureDecisionListView.as_view()),
    # Stage 6.3: the design-change loop. The request is recorded on the LLD
    # timeline; no design row is written (see supervision/design_change.py).
    path(
        'features/<uuid:feature_id>/request-design-revision/',
        FeatureDesignRevisionView.as_view(),
    ),
    path('projects/<uuid:project_id>/decisions/', ProjectDecisionListView.as_view()),
    path('features/<uuid:feature_id>/photos/', FeaturePhotosView.as_view()),
    # AI measurements is turned off: tape measurement is the only reading path.
    # The view stays in supervision/views.py for when it comes back.
    # path(
    #     'features/<uuid:feature_id>/ai-measurements/',
    #     FeatureAiMeasurementView.as_view(),
    # ),
    # Reads a tape measure in one stored photo and returns the span it covers;
    # writes nothing, the engineer confirms the form.
    path(
        'features/<uuid:feature_id>/tape-measurements/',
        FeatureTapeMeasurementView.as_view(),
    ),
    # The live viewfinder's reading: one frame in, the same reader's verdict
    # out, nothing written and no project involved (see TapeFrameView).
    path('tape/frame/', TapeFrameView.as_view()),
    path(
        'features/<uuid:feature_id>/photos/<uuid:photo_id>/',
        FeaturePhotoDetailView.as_view(),
    ),
]
