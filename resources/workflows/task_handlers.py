"""Composition root for workflow task handlers."""

from core.task.handlers import register_task_handler
from resources.workflows.dataset_task_handlers import (
    DatasetAnnotateTaskHandler,
    DatasetPrepareTaskHandler,
)
from resources.workflows.hypoxemia.task_handler import (
    HypoxemiaDatasetTaskHandler,
    HypoxemiaTrainingTaskHandler,
)
from resources.workflows.yolo_task_handler import (
    YoloInferenceTaskHandler,
    YoloTrainingTaskHandler,
)

training = HypoxemiaTrainingTaskHandler()
processing = HypoxemiaDatasetTaskHandler()
register_task_handler("hypoxemia-training", training)
register_task_handler("hypoxemia-data-processing", processing)
register_task_handler("timeseries-training", training)
register_task_handler("timeseries-data-processing", processing)
register_task_handler("yolo-training", YoloTrainingTaskHandler())
register_task_handler("yolo-inference", YoloInferenceTaskHandler())
register_task_handler("dataset-annotate", DatasetAnnotateTaskHandler())
register_task_handler("dataset-prepare", DatasetPrepareTaskHandler())
