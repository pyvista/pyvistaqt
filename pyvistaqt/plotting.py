"""
This module contains the QtInteractor and BackgroundPlotter.

Diagram
^^^^^^^

Inheritance:

.. code-block:: none

    BackgroundPlotter
    +-- QtInteractor
        |-- QVTKRenderWindowInteractor  (pyvistaqt.rwi: FBO-based, no native
        |   +-- QOpenGLWidget            window handle -- Wayland-compatible)
        +-- BasePlotter

    MainWindow
    +-- QMainWindow

Implementation
^^^^^^^^^^^^^^

.. code-block:: none

    BackgroundPlotter.__init__(...) -> None
    |-- self.app_window: MainWindow = app_window_class(title=...)
    |-- self.frame: QFrame = QFrame(parent=self.app_window)
    +-- QtInteractor.__init__(parent=self.frame)
        |-- with _no_base_plotter_init():
        |   +-- QVTKRenderWindowInteractor.__init__(parent=parent)
        |       +-- QOpenGLWidget.__init__(parent)
        |-- BasePlotter.__init__(**kwargs)
        +-- self.render_window: vtkRenderWindow = self.GetRenderWindow()

Because ``QVTKRenderWindowInteractor.__init__`` calls
``QOpenGLWidget.__init__`` and the Qt bindings continue the cooperative
``super()`` chain past the Qt classes, this triggers a spurious
``BasePlotter.__init__`` call with no arguments. This cannot be solved by
using ``super()`` because ``QVTKRenderWindowInteractor.__init__`` does not
use ``super()``, and the chaining happens inside Qt's widget initialization,
outside of our control. We therefore temporarily monkey-patch
``BasePlotter.__init__`` with a no-op during the
``QVTKRenderWindowInteractor.__init__`` call (see ``_no_base_plotter_init``),
then call ``BasePlotter.__init__`` explicitly with the real arguments.
"""  # noqa: D404

from collections.abc import Callable
from collections.abc import Generator
import contextlib
from functools import wraps
import logging
import os
import sys
import time
from typing import Any
from typing import cast
import warnings

import numpy as np
import pyvista
from pyvista import global_theme
from pyvista.plotting import BasePlotter
from pyvista.plotting.render_window_interactor import RenderWindowInteractor
from qtpy import QtCore
from qtpy import QtGui
from qtpy.QtCore import QTimer
from qtpy.QtCore import Signal
from qtpy.QtWidgets import QAction
from qtpy.QtWidgets import QApplication
from qtpy.QtWidgets import QFrame
from qtpy.QtWidgets import QGestureEvent
from qtpy.QtWidgets import QGridLayout
from qtpy.QtWidgets import QLayout
from qtpy.QtWidgets import QMenuBar
from qtpy.QtWidgets import QPinchGesture
from qtpy.QtWidgets import QToolBar
from qtpy.QtWidgets import QVBoxLayout
from qtpy.QtWidgets import QWidget

from pyvistaqt._vtk import vtkGenericRenderWindowInteractor

from .counter import Counter
from .dialog import FileDialog
from .dialog import ScaleAxesDialog
from .editor import Editor
from .rwi import QVTKRenderWindowInteractor
from .rwi import _device_size
from .utils import _check_type
from .utils import _create_menu_bar
from .utils import _declared_gl_backend
from .utils import _setup_application
from .utils import _setup_ipython
from .utils import _setup_off_screen
from .utils import _setup_terminal_output_fix
from .window import MainWindow

LOG = logging.getLogger("pyvistaqt")
LOG.addHandler(logging.NullHandler())

# pyvista 0.50 deprecated ``ren_win`` and made ``render_window`` settable.
_RENDER_WINDOW_SETTABLE = BasePlotter.render_window.fset is not None
_PYVISTA_VERSION = tuple(int(part) for part in pyvista.__version__.split(".")[:2])
# pyvista 0.49 moved trame to the lazily loaded ``trame`` plotter component.
_HAS_TRAME_COMPONENT = _PYVISTA_VERSION >= (0, 49)

# How ``render_signal`` reaches ``_render``. On macOS, render() defers the
# actual render to a later event-loop iteration: rendering synchronously from
# inside VTK callbacks (e.g., cell picking) segfaulted there (pyvista#603).
# Elsewhere, AutoConnection renders directly when emitted on the GUI thread and
# queues when emitted from a worker thread.
_RENDER_CONNECTION = QtCore.Qt.ConnectionType.QueuedConnection if sys.platform == "darwin" else QtCore.Qt.ConnectionType.AutoConnection

SAVE_CAM_BUTTON_TEXT = "Save Camera"
CLEAR_CAMS_BUTTON_TEXT = "Clear Cameras"


def resample_image(arr: np.ndarray, max_size: int = 400) -> np.ndarray:
    """Resample a square image to an image of max_size."""
    dim = np.max(arr.shape[0:2])
    max_size = min(max_size, dim)
    x_size, y_size, _ = arr.shape
    s_x = int(np.ceil(x_size / max_size))
    s_y = int(np.ceil(y_size / max_size))
    arr = arr[::s_x, ::s_y, :]
    # With a non-divisible stride the result can be smaller than max_size
    # (it is centered below) but never larger, as ceil(size / max_size)
    # strides yield at most max_size samples.
    img = np.zeros((max_size, max_size, arr.shape[2]), dtype=arr.dtype)
    x_l = (max_size - arr.shape[0]) // 2
    y_l = (max_size - arr.shape[1]) // 2
    img[x_l : arr.shape[0] + x_l, y_l : arr.shape[1] + y_l, :] = arr
    return img


def pad_image(arr: np.ndarray, max_size: int = 400) -> np.ndarray:
    """Pad an image to a square then resamples to max_size."""
    dim = np.max(arr.shape)
    img = np.zeros((dim, dim, arr.shape[2]), dtype=arr.dtype)
    x_l = (dim - arr.shape[0]) // 2
    y_l = (dim - arr.shape[1]) // 2
    img[x_l : arr.shape[0] + x_l, y_l : arr.shape[1] + y_l, :] = arr
    return resample_image(img, max_size=max_size)


def _ndarray_to_qpixmap(img: np.ndarray) -> QtGui.QPixmap:
    """Convert a C-ordered uint8 (h, w, 3 | 4) RGB(A) array to a QPixmap."""
    fmt = QtGui.QImage.Format.Format_RGBA8888 if img.shape[2] == 4 else QtGui.QImage.Format.Format_RGB888
    # QImage does not copy the data, so ``buf`` must outlive the QImage until
    # QPixmap.fromImage has copied it. Pass the row stride explicitly:
    # otherwise Qt assumes 32-bit-aligned scanlines, which skews RGB images
    # whose width * 3 is not a multiple of 4 (and reads past the buffer).
    # The bindings accept any buffer, but the stubs only declare bytes-likes.
    buf = np.ascontiguousarray(img)
    image = QtGui.QImage(buf, buf.shape[1], buf.shape[0], buf.strides[0], fmt)  # ty: ignore[no-matching-overload]
    pixmap = QtGui.QPixmap.fromImage(image)
    del image, buf
    return pixmap


@contextlib.contextmanager
def _no_base_plotter_init() -> Generator[None, None, None]:
    init = BasePlotter.__init__
    # Deliberately monkeypatch BasePlotter.__init__ to a no-op for the duration.
    BasePlotter.__init__ = lambda *args, **kwargs: None  # noqa: ARG005
    try:
        yield
    finally:
        BasePlotter.__init__ = init


class QtInteractor(QVTKRenderWindowInteractor, BasePlotter):
    """
    Extend QVTKRenderWindowInteractor class.

    This adds the methods available to pyvista.Plotter.

    Parameters
    ----------
    parent :
        Qt parent.

    title :
        Title of plotting window.

    multi_samples :
        The number of multi-samples used to mitigate aliasing. 4 is a
        good default but 8 will have better results with a potential
        impact on performance.

    line_smoothing :
        If True, enable line smoothing

    point_smoothing :
        If True, enable point smoothing

    polygon_smoothing :
        If True, enable polygon smoothing

    auto_update :
        Number of times per second to re-render the scene on a timer,
        whether or not anything changed. ``True`` means once per second.
        Defaults to ``False`` (off): the scene re-renders when you call
        PyVista methods such as ``add_mesh``, interact with the mouse, or
        call ``render()``. Turn it on only if you change data in place
        (for example ``mesh.points[:] = ...``) and do not want to call
        ``render()`` yourself. Each timed render redraws the whole scene,
        so the cost grows with window size and scene complexity, and with
        software OpenGL (such as Mesa llvmpipe) it can use several CPU
        cores while the window sits idle.

        .. versionchanged:: 0.15
           The default changed from ``5.0`` to ``False``.

    wflags : optional
        Qt window flags passed to the underlying ``QOpenGLWidget``.

    stereo : optional
        Not supported: this widget renders into Qt-managed framebuffer
        objects, which have no quad-buffer stereo, so a truthy value warns
        and is ignored. Use ``enable_stereo_render()`` for anaglyph stereo.

    """

    # Signals must be class attributes
    render_signal = Signal()
    key_press_event_signal = Signal(vtkGenericRenderWindowInteractor, str)

    def __init__(  # noqa: C901, PLR0912, PLR0913
        self,
        parent: QWidget | None = None,
        title: str | None = None,
        off_screen: bool | None = None,  # noqa: FBT001
        multi_samples: int | None = None,
        line_smoothing: bool = False,  # noqa: FBT001, FBT002
        point_smoothing: bool = False,  # noqa: FBT001, FBT002
        polygon_smoothing: bool = False,  # noqa: FBT001, FBT002
        auto_update: float | bool = False,  # noqa: FBT001, FBT002
        **kwargs: Any,  # noqa: ANN401
    ) -> None:
        """Initialize Qt interactor."""
        LOG.debug("QtInteractor init start")
        self._url: QtCore.QUrl | None = None
        self._render_pending = False

        # Cannot use super() here because
        # QVTKRenderWindowInteractor silently swallows all kwargs
        # because they use **kwargs in their constructor...
        qvtk_kwargs = {"parent": parent}
        for key in ("stereo", "iren", "rw", "wflags"):
            if key in kwargs:
                qvtk_kwargs[key] = kwargs.pop(key)
        with _no_base_plotter_init():
            QVTKRenderWindowInteractor.__init__(self, **qvtk_kwargs)
        BasePlotter.__init__(self, **kwargs)
        # backward compat for when we had this as a separate class
        self.interactor = self

        if multi_samples is None:
            multi_samples = global_theme.multi_samples

        self.setAcceptDrops(True)

        # Create and start the interactive renderer
        render_window = self.GetRenderWindow()
        if _RENDER_WINDOW_SETTABLE:
            self.render_window = render_window
        else:
            self.ren_win = render_window
        render_window.SetMultiSamples(multi_samples)
        if line_smoothing:
            render_window.LineSmoothingOn()
        if point_smoothing:
            render_window.PointSmoothingOn()
        if polygon_smoothing:
            render_window.PolygonSmoothingOn()

        for renderer in self.renderers:
            renderer.view_isometric()
            render_window.AddRenderer(renderer)

        self.render_signal.connect(self._render, _RENDER_CONNECTION)
        self.key_press_event_signal.connect(super().key_press_event)

        self.background_color = global_theme.background
        if title:
            self.setWindowTitle(title)

        if off_screen is None:
            off_screen = pyvista.OFF_SCREEN

        self._setup_interactor(off_screen)

        if off_screen:
            render_window.SetOffScreenRendering(1)
        else:
            self._setup_key_press()

        # Make the render timer but only activate if using auto update
        self.render_timer = QTimer(parent=self)
        if float(auto_update) > 0.0:  # Can be False as well
            # Periodically re-render the window from the GUI thread.
            # Sometimes directly modifying object data doesn't trigger
            # Modified() and upstream objects won't be updated.  This
            # ensures the render window stays updated without consuming too
            # many resources.
            twait = int((auto_update**-1) * 1000.0)
            self.render_timer.timeout.connect(self._auto_render)
            self.render_timer.start(twait)

        if global_theme.depth_peeling["enabled"] and self.enable_depth_peeling():
            for renderer in self.renderers:
                renderer.enable_depth_peeling()

        # Set some private attributes that let BasePlotter know
        #   that this is safely rendering
        self._first_time = False  # Crucial!
        # self._rendered = True  # this is handled in render()  # noqa: ERA001
        LOG.debug("QtInteractor init stop")

    def enable_depth_peeling(self, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        """
        Enable depth peeling, declaring the GL backend pyvista should probe with.

        pyvista probes for depth peeling support by rendering into a throwaway
        render window whose class it infers from the environment, and that
        inference is wrong for a Qt application running on ``xcb`` inside a
        Wayland session. See ``_gl_backend_for``.
        """
        with _declared_gl_backend():
            return bool(super().enable_depth_peeling(*args, **kwargs))

    def _setup_interactor(self, off_screen: bool) -> None:  # noqa: FBT001
        self._off_screen = off_screen
        if off_screen:
            self.iren: Any = None
        else:
            self.iren = RenderWindowInteractor(self, interactor=self.GetRenderWindow().GetInteractor())
            # slows window update?
            self.iren.interactor.RemoveObservers("MouseMoveEvent")  # ty: ignore[missing-union-attribute]
            self.iren.initialize()
            self.enable_trackball_style()

    def _setup_key_press(self) -> None:
        self._observers: dict[None, None] = {}  # Map of events to observers of self.iren
        self.iren.add_observer("KeyPressEvent", self.key_press_event)
        self.reset_key_events()

    def _check_has_ren_win(self) -> None:
        """
        Make the render window current before pyvista's is-current check.

        The FBO-backed ``vtkGenericOpenGLRenderWindow`` is only "current" while
        the widget's Qt OpenGL context is, which is generally not the case when
        pyvista's image/screenshot APIs are called from the event loop.
        ``MakeCurrent`` is serviced by the widget and makes the check pass. A
        widget that never painted (hidden, or shown without the event loop
        spinning) has no context to make current yet, so realize it offscreen
        first.
        """
        if self.render_window is not None:
            self._ensure_initialized()
            self.render_window.MakeCurrent()
            # pyvista renders and then reads the image back. Where ``render``
            # is deferred to the event loop (macOS), the image would be the
            # previous frame, so run the pending render now.
            if self._render_pending:
                self._render_now()
        BasePlotter._check_has_ren_win(self)  # noqa: SLF001

    def gesture_event(self, event: QGestureEvent) -> bool:
        """Handle gesture events."""
        pinch = cast("QPinchGesture", event.gesture(QtCore.Qt.GestureType.PinchGesture))
        if pinch:
            self.camera.Zoom(pinch.scaleFactor())
            event.accept()
            self.update()
        return True

    def key_press_event(self, obj: Any, event: Any) -> None:  # noqa: ANN401
        """Call `key_press_event` using a signal."""
        self.key_press_event_signal.emit(obj, event)

    @wraps(BasePlotter.render)
    def _render(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        """Wrap ``BasePlotter.render``."""
        self._render_pending = False
        return BasePlotter.render(self, *args, **kwargs)

    def _render_now(self) -> None:
        """Render synchronously on the GUI thread, or ask it to from another thread."""
        if QtCore.QThread.currentThread() is self.thread():
            self._render_pending = False
            BasePlotter.render(self)
        else:
            self.render()

    def _auto_render(self) -> None:
        """
        Render from the auto-update timer, skipping unsafe window states.

        The render timer keeps ticking for the lifetime of the widget, but it
        must not render an on-screen interactor whose window is not currently
        visible (for example, one the user has just closed). Rendering then
        calls into an unmapped or finalized OpenGL context, which can freeze
        or crash *other* ``QtInteractor`` windows that share that context.
        See issue #762.
        """
        if not getattr(self, "_off_screen", False) and not self.isVisible():
            return
        self.render()

    def render(self) -> None:  # ty: ignore[incompatible-method-override]
        """
        Render the scene through ``render_signal``.

        The render runs on the GUI thread: directly when called from it (or
        deferred to the event loop on macOS), and queued when called from a
        worker thread. Use ``_render`` to render synchronously.
        """
        # Never render after the plotter has been closed: the render window has
        # been finalized and touching its OpenGL context can crash (see #762).
        if getattr(self, "_closed", False):
            return
        self._rendered = True  # Crucial for BasePlotter to know this has rendered
        self._render_pending = True  # until ``_render`` runs
        with contextlib.suppress(RuntimeError):  # wrapped C/C++ object has been deleted
            self.render_signal.emit()

    def write_frame(self) -> None:
        """
        Write a single frame to the movie file, rendering the scene first.

        ``BasePlotter.write_frame`` relies on ``update()`` to render, but on a
        Qt widget that only schedules a repaint, so without an explicit render
        every frame written from a loop would be the same stale image.
        """
        self._render_now()
        BasePlotter.write_frame(self)

    @wraps(BasePlotter.enable)
    def enable(self) -> None:
        """Wrap ``BasePlotter.enable``."""
        self.setEnabled(True)
        return BasePlotter.enable(self)

    @wraps(BasePlotter.disable)
    def disable(self) -> None:
        """Wrap ``BasePlotter.disable``."""
        self.setDisabled(True)
        return BasePlotter.disable(self)

    def link_views_across_plotters(self, other_plotter: Any, view: int = 0, other_views: Any = None) -> None:  # noqa: ANN401
        """
        Link the views' cameras across two plotters.

        Parameters
        ----------
        other_plotter: BackgroundPlotter
            The plotter whose views will be linked.
        view: int
            Link the views in `other_plotter` to the this view index.
        other_views: int | list of int
            Link these views from `other_plotter` to the reference view. The default
            is None, in which case all views from `other_plotter` will be linked to
            the reference view.

        Note
        ----
        For linking views belonging to a single plotter, please use
        pyvista's `Plotter.link_views` method.

        """
        if other_views is None:
            other_views = np.arange(len(other_plotter.renderers))
        elif isinstance(other_views, int):
            other_views = np.asarray([other_views])
        else:
            other_views = np.asarray(other_views)

        if not np.issubdtype(other_views.dtype, np.integer):
            msg = f"Expected `other_views` type is int, or list or tuple of ints, but {other_views.dtype} is given"
            raise TypeError(msg)

        renderer = self.renderers[view]
        for view_index in other_views:
            other_plotter.renderers[view_index].camera = renderer.camera

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:  # noqa: N802
        """
        Event is called when something is dropped onto the vtk window.

        Only triggers event when event contains file paths that
        exist.  User can drop anything in this window and we only want
        to allow files.
        """
        try:
            for url in event.mimeData().urls():
                # toLocalFile, not path: on Windows path() is "/C:/..."
                if os.path.isfile(url.toLocalFile()):  # noqa: PTH113
                    # only call accept on files
                    event.accept()
        except OSError as exception:  # pragma: no cover
            warnings.warn(f"Exception when dragging files: {exception!s}")  # noqa: B028

    def dropEvent(self, event: QtGui.QDropEvent) -> None:  # noqa: N802
        """Event is called after dragEnterEvent."""
        try:
            for url in event.mimeData().urls():
                self._url = url
                filename = self._url.toLocalFile()
                if os.path.isfile(filename):  # noqa: PTH113
                    self.add_mesh(pyvista.read(filename))
                    event.accept()
        except OSError as exception:  # pragma: no cover
            warnings.warn(f"Exception when dropping files: {exception!s}")  # noqa: B028

    def closeEvent(self, evt: QtGui.QCloseEvent) -> None:  # noqa: N802
        """Stop the render timer before the widget is finalized (see #762)."""
        if hasattr(self, "render_timer"):
            self.render_timer.stop()
        super().closeEvent(evt)

    def close(self) -> None:  # ty: ignore[incompatible-method-override]
        """Quit application (intentionally returns None, unlike QWidget.close)."""
        if getattr(self, "_closed", True):  # if it doesn't exist, error during init
            return
        if hasattr(self, "render_timer"):
            self.render_timer.stop()
        LOG.debug("QtInteractor.close BasePlotter.close")
        BasePlotter.close(self)
        LOG.debug("QtInteractor.close QtRenderWindowInteractor.close")
        QVTKRenderWindowInteractor.close(self)
        # Qt LeaveEvent requires _Iren so we use _FakeIren instead of None
        # to resolve the ref to vtkGenericRenderWindowInteractor
        self._Iren = _FakeEventHandler()
        for key in ("_RenderWindow", "renderer"):
            with contextlib.suppress(AttributeError):
                setattr(self, key, None)
        LOG.debug("QtInteractor.close done")


class BackgroundPlotter(QtInteractor):
    """
    Qt interactive plotter.

    Background plotter for pyvista that allows you to maintain an
    interactive plotting window without blocking the main python
    thread.

    Parameters
    ----------
    show :
        Show the plotting window.  If ``False``, show this window by
        running ``show()``

    app : optional
        Creates a `QApplication` if left as `None`.

    window_size :
        Size of the render area in pixels (the menu bar, toolbars and
        margins are added around it). Defaults to the theme's
        ``window_size``, ``[1024, 768]`` unless changed.

    off_screen :
        Renders off screen when True.  Useful for automated
        screenshots or debug testing.

    allow_quit_keypress :
        Allow user to exit by pressing ``"q"``.

    toolbar : bool
        If True, display the default camera toolbar. Defaults to True.

    menu_bar : bool
        If True, display the default main menu. Defaults to True.

    editor: bool
        If True, display the VTK object editor. Defaults to True.

    update_app_icon :
        If True, update_app_icon will be called automatically to update the
        Qt app icon based on the current rendering output. If None, the
        logo of PyVista will be used. If False, no icon will be set.
        Defaults to None.

    title : str, optional
        Title of plotting window.

    multi_samples : int, optional
        The number of multi-samples used to mitigate aliasing. 4 is a
        good default but 8 will have better results with a potential
        impact on performance.

    line_smoothing : bool, optional
        If True, enable line smoothing

    point_smoothing : bool, optional
        If True, enable point smoothing

    polygon_smoothing : bool, optional
        If True, enable polygon smoothing

    auto_update : float, bool, optional
        Number of times per second to re-render the scene on a timer,
        whether or not anything changed. Defaults to ``5.0``, so data
        changed in place (for example ``mesh.points[:] = ...``) shows up
        without calling ``render()``. ``True`` means once per second;
        ``False`` or ``0`` turns the timer off. Each timed render redraws
        the whole scene, so with large windows, complex scenes, or
        software OpenGL (such as Mesa llvmpipe) the idle CPU cost can be
        high. Pass ``auto_update=False`` and call ``render()`` after your
        changes to avoid it.

    app_window_class : None, class, optional
        A subclass of MainWindow to use when creating the app window.

    Examples
    --------
    >>> import pyvista as pv
    >>> from pyvistaqt import BackgroundPlotter
    >>> plotter = BackgroundPlotter()
    >>> _ = plotter.add_mesh(pv.Sphere())

    """

    ICON_TIME_STEP = 5.0
    # app window size minus render area, measured by the window_size setter
    _window_chrome: tuple[int, int] = (0, 0)

    def __init__(  # noqa: PLR0913, PLR0915
        self,
        show: bool = True,  # noqa: FBT001, FBT002
        app: QApplication | None = None,
        window_size: tuple[int, int] | None = None,
        off_screen: bool | None = None,  # noqa: FBT001
        allow_quit_keypress: bool = True,  # noqa: FBT001, FBT002
        toolbar: bool = True,  # noqa: FBT001, FBT002
        menu_bar: bool = True,  # noqa: FBT001, FBT002
        editor: bool = True,  # noqa: FBT001, FBT002
        update_app_icon: bool | None = None,  # noqa: FBT001
        app_window_class: type[MainWindow] | None = None,
        auto_update: float | bool = 5.0,  # noqa: FBT001
        **kwargs: Any,  # noqa: ANN401
    ) -> None:
        """Initialize the qt plotter."""
        # avoid recursion of the close() function by setting
        # self._closed=True until the BasePlotter.__init__
        # is called
        self._closed = True
        LOG.debug("BackgroundPlotter init start")
        _check_type(show, "show", [bool])
        _check_type(app, "app", [QApplication, type(None)])
        _check_type(window_size, "window_size", [tuple, list, type(None)])
        _check_type(off_screen, "off_screen", [bool, type(None)])
        _check_type(allow_quit_keypress, "allow_quit_keypress", [bool])
        _check_type(toolbar, "toolbar", [bool])
        _check_type(menu_bar, "menu_bar", [bool])
        _check_type(editor, "editor", [bool])
        _check_type(update_app_icon, "update_app_icon", [bool, type(None)])

        # toolbar
        LOG.debug("BackgroundPlotter init toolbar")
        self._view_action: QAction | None = None
        self.default_camera_tool_bar: QToolBar | None = None
        self.saved_camera_positions: list | None = None
        self.saved_cameras_tool_bar: QToolBar | None = None
        self._saved_camera_key_positions: dict[str, list] = {}
        self._saved_camera_keys: set[str] = set()
        # menu bar
        LOG.debug("BackgroundPlotter init menubar")
        self.main_menu: QMenuBar | None = None
        self._edl_action: QAction | None = None
        self._menu_close_action: QAction | None = None
        self._parallel_projection_action: QAction | None = None
        # editor
        self.editor: Editor | None = None
        self._editor_action: QAction | None = None

        self.active = True
        self.counters: list[Counter] = []
        self.allow_quit_keypress = allow_quit_keypress

        if window_size is None:
            theme_size = global_theme.window_size
            window_size = (theme_size[0], theme_size[1])

        # Remove notebook argument in case user passed it
        kwargs.pop("notebook", None)

        LOG.debug("BackgroundPlotter init setup ipython")
        self.ipython = _setup_ipython()
        LOG.debug("BackgroundPlotter init setup app")
        self.app = _setup_application(app)
        _setup_terminal_output_fix(self.app)
        LOG.debug("BackgroundPlotter init setup offscreen")
        self.off_screen = _setup_off_screen(off_screen)
        if app_window_class is None:
            app_window_class = MainWindow
        LOG.debug("BackgroundPlotter init app window class %s", app_window_class)
        self.app_window = app_window_class(title=kwargs.get("title", global_theme.title))
        self.frame = QFrame(parent=self.app_window)
        self.frame.setFrameStyle(QFrame.Shape.NoFrame)
        vlayout = QVBoxLayout()
        LOG.debug("BackgroundPlotter init super")
        super().__init__(parent=self.frame, off_screen=off_screen, auto_update=auto_update, **kwargs)
        assert not self._closed  # noqa: S101
        vlayout.addWidget(self)
        self.frame.setLayout(vlayout)
        self.app_window.setCentralWidget(self.frame)
        self.app_window.grabGesture(QtCore.Qt.GestureType.PinchGesture)
        self.app_window.signal_gesture.connect(self.gesture_event)
        self.app_window.signal_close.connect(self._close)

        if menu_bar:
            self.add_menu_bar()
            if editor:
                self.add_editor()
        if toolbar:
            self.add_toolbars()

        if show and not self.off_screen:  # pragma: no cover
            self.app_window.show()

        self.window_size = window_size
        self._last_update_time = -np.inf
        self._last_window_size = self.window_size
        self._last_camera_pos = self.camera_position

        if update_app_icon:
            self.add_callback(self.update_app_icon)
        elif update_app_icon is None:
            self.set_icon(os.path.join(os.path.dirname(__file__), "data", "pyvista_logo_square.png"))  # noqa: PTH118, PTH120
        else:
            assert update_app_icon is False  # noqa: S101

        # Keypress events
        if self.iren is not None:
            self.add_key_event("S", self._qt_screenshot)  # shift + s
        LOG.debug("BackgroundPlotter init stop")

    def reset_key_events(self) -> None:
        """
        Reset all of the key press events to their defaults.

        Handles closing configuration for q-key.
        """
        super().reset_key_events()
        if self.allow_quit_keypress:
            self.add_key_event("q", self.close)

    def scale_axes_dialog(self, show: bool = True) -> ScaleAxesDialog:  # noqa: FBT001, FBT002
        """Open scale axes dialog."""
        return ScaleAxesDialog(self.app_window, self, show=show)

    def close(self) -> None:
        """
        Close the plotter.

        This function closes the window which in turn will
        close the plotter through `signal_close`.

        """
        if not self._closed:
            # Can get:
            #
            #     RuntimeError: wrapped C/C++ object of type MainWindow has
            #     been deleted
            #
            # So let's be safe and try/except this in case of a problem.
            LOG.debug("BackgroundPlotter.close app_window.close()")
            with contextlib.suppress(Exception):  # pragma: no cover
                self.app_window.close()
                # Schedule the window (and its child menus/toolbars/editor)
                # for deletion. Otherwise those Qt objects outlive the close
                # and their signal connections keep the closures they hold --
                # which capture ``self`` -- alive, leaking the whole plotter.
                self.app_window.deleteLater()
            LOG.debug("BackgroundPlotter.close done")

    def _close(self) -> None:
        super().close()

    def update_app_icon(self) -> None:
        """Update the app icon if the user is not trying to resize the window."""
        if os.name == "nt" or not hasattr(self, "_last_window_size"):  # pragma: no cover
            # DO NOT EVEN ATTEMPT TO UPDATE ICON ON WINDOWS
            return
        cur_time = time.time()
        if self._last_window_size != self.window_size:  # pragma: no cover
            # Window size hasn't remained constant since last render.
            # This means the user is resizing it so ignore update.
            pass
        elif (cur_time - self._last_update_time > BackgroundPlotter.ICON_TIME_STEP) and self._last_camera_pos != self.camera_position:
            # its been a while since last update OR
            # the camera position has changed and its been at least one second

            # Update app icon as preview of the window
            self.set_icon(pad_image(self.image))

            # Update trackers
            self._last_update_time = cur_time
            self._last_camera_pos = self.camera_position
        # Update trackers
        self._last_window_size = self.window_size

    def set_icon(self, img: np.ndarray | str) -> None:
        """
        Set the icon image.

        Parameters
        ----------
        img : numpy.ndarray, shape (w, h, c) | str
            The image. Should be uint8 and square (w == h).
            Can have 3 or 4 color/alpha channels (``c``).
            Can also be a string path that QIcon can load.

        Notes
        -----
        Currently string paths can silently fail, so make sure your path
        is something that produces a valid ``QIcon(img)``.

        """
        if not (
            isinstance(img, np.ndarray) and img.ndim == 3 and img.shape[0] == img.shape[1] and img.dtype == np.uint8 and img.shape[-1] in (3, 4)
        ) and not isinstance(img, str):
            msg = "img must be 3D uint8 ndarray with shape[0] == shape[1] and shape[2] == 3 or 4, or str"
            raise ValueError(msg)
        # For a str, there is currently no way to check if the path is actually
        # correct (want to allow resource paths and the like so os.path.isfile
        # is no good) and icon.isNull() returns False even if the path is bogus.
        icon = QtGui.QIcon(_ndarray_to_qpixmap(img) if isinstance(img, np.ndarray) else img)
        self.app.setWindowIcon(icon)

    def _qt_screenshot(self, show: bool = True) -> FileDialog:  # noqa: FBT001, FBT002
        return FileDialog(
            self.app_window,
            filefilter=["Image File (*.png)", "JPEG (*.jpeg)"],
            show=show,
            callback=self.screenshot,
        )

    def _qt_export_vtkjs(self, show: bool = True) -> FileDialog:  # noqa: FBT001, FBT002
        """
        Spawn an save file dialog to export a vtksz file.

        The exported file can be viewed with the OfflineLocalView viewer
        available at https://kitware.github.io/vtk-js/examples/OfflineLocalView.html

        """
        if _HAS_TRAME_COMPONENT:
            # ``filename`` is keyword-only on trame-pyvista 0.1.0.
            trame = self.trame
            callback = lambda fn: trame.export_vtksz(filename=fn)  # noqa: E731
        else:
            callback = self.export_vtksz  # pyvista 0.40 to 0.48

        return FileDialog(
            self.app_window,
            filefilter=["VTK.js File(*.vtksz)"],
            show=show,
            callback=callback,
        )

    def _toggle_edl(self) -> None:
        if self.renderer._render_passes._edl_pass is not None:  # noqa: SLF001
            return self.renderer.disable_eye_dome_lighting()
        return self.renderer.enable_eye_dome_lighting()

    def _toggle_parallel_projection(self) -> None:
        if self.camera.GetParallelProjection():
            return self.disable_parallel_projection()
        return self.enable_parallel_projection()

    @property
    def window_size(self) -> tuple[int, int]:
        """
        Return or set the render area size in logical pixels.

        As with :class:`pyvista.Plotter`, this is the size of the rendered
        scene (and of screenshots at a device pixel ratio of 1), not of the
        application window: setting it grows the window around the render
        area to make room for the menu bar, toolbars and margins.

        .. versionchanged:: 0.15
           This used to be the size of the whole application window.
        """
        if self.isVisible():
            return self.width(), self.height()
        # A hidden window only lays out its children when shown, so derive the
        # render area from the window size and the chrome measured when the
        # size was last set; this follows resizes of the hidden window.
        extra_w, extra_h = self._window_chrome
        return self.app_window.width() - extra_w, self.app_window.height() - extra_h

    @window_size.setter
    def window_size(self, window_size: tuple[int, int]) -> None:  # ty: ignore[incompatible-property-override]
        """Set the render area size, resizing the window around it."""
        width, height = (int(s) for s in window_size)
        # The window chrome (menu bar, toolbars, layout margins) is whatever
        # the layout gives the window beyond the render area. Activating the
        # layouts settles it synchronously, even for a window not shown yet.
        # It can depend on the window width (toolbars wrap), so re-measure
        # after resizing and correct; one pass is normally enough. Always end
        # with a layout at the final size, so that no child keeps a stale
        # geometry (embedding code may move the widget into its own layout).
        for _ in range(3):
            self._activate_layouts()
            extra_w = self.app_window.width() - self.width()
            extra_h = self.app_window.height() - self.height()
            self._window_chrome = (extra_w, extra_h)
            if (self.width(), self.height()) == (width, height):
                break
            target = (width + extra_w, height + extra_h)
            self.app_window.setBaseSize(*target)
            self.app_window.resize(*target)
        # The FBO widget only syncs VTK's size to the widget in resizeGL,
        # which needs a realized widget, so seed the size for rendering APIs
        # (image/screenshot) used before the window is ever shown -- the old
        # native-window interactor created a correctly-sized window on demand.
        # Once realized, resizeGL owns the size.
        if self._ctx is None:
            # Match resizeGL, which sizes VTK in device pixels.
            dpr = self.devicePixelRatioF()
            render_window = self.GetRenderWindow()
            render_window.SetSize(*_device_size(width, height, dpr))
            render_window.SetDPI(round(72 * dpr))

    def _activate_layouts(self) -> None:
        """Lay out every widget from here up to the window now, not at the next event."""
        chain = []
        widget = self.parentWidget()
        while widget is not None and all(widget is not w for w in chain):
            chain.append(widget)
            widget = widget.parentWidget()
        # Top down: each layout sizes its children from its own widget's size,
        # which the layout above it has to settle first.
        for widget in reversed(chain):
            layout = widget.layout()
            # isinstance, not "is not None": PySide can hand back a stale
            # wrapper that is not a QLayout
            if isinstance(layout, QLayout):
                # A hidden widget defers its resize event, which is what
                # normally invalidates the layout, so activate() alone would
                # keep the old geometry.
                layout.invalidate()
                layout.activate()

    def __del__(self) -> None:  # pragma: no cover
        """Delete the qt plotter."""
        self.close()

    def add_callback(self, func: Callable, interval: int = 1000, count: int | None = None) -> QTimer:
        """
        Add a function that can update the scene in the background.

        Parameters
        ----------
        func :
            Function to be called with no arguments.
        interval :
            Time interval between calls to `func` in milliseconds.
        count :
            Number of times `func` will be called. If None,
            `func` will be called until the main window is closed.

        Returns
        -------
        timer : QTimer
            The timer that calls ``func``. Call its ``stop()`` method to stop
            the callbacks early.

        """
        timer = QTimer(parent=self.app_window)
        timer.timeout.connect(func)
        timer.start(interval)
        self.app_window.signal_close.connect(timer.stop)
        if count is not None:
            counter = Counter(count)
            counter.signal_finished.connect(timer.stop)
            timer.timeout.connect(counter.decrease)
            self.counters.append(counter)
        self._callback_timer = timer  # the most recent one, kept for backward compat
        return timer

    def save_camera_position(self) -> None:
        """Save camera position to saved camera menu for recall."""
        if self.saved_camera_positions is None or self.saved_cameras_tool_bar is None:
            return  # no camera toolbar (toolbar=False)
        self.saved_camera_positions.append(self.camera_position)
        ncam = len(self.saved_camera_positions)
        key = str(ncam)
        # A snapshot of (position, focal_point, viewup), detached from the camera.
        camera_position = self.camera_position.to_list()

        def load_camera_position() -> None:
            self.camera_position = camera_position

        self.saved_cameras_tool_bar.addAction(f"Cam {ncam}", load_camera_position)
        if ncam >= 10:
            return
        self._saved_camera_key_positions[key] = camera_position
        # Each number key is bound once and looks its position up when pressed,
        # so clear_camera_positions never has to remove a key callback (pyvista
        # can only drop every callback on a key, including the user's own).
        # Older pyvista (e.g., 0.43) add_key_event fails on an off-screen (None) iren
        if key not in self._saved_camera_keys and self.iren is not None:

            def load_saved_camera_position() -> None:
                position = self._saved_camera_key_positions.get(key)
                if position is not None:
                    self.camera_position = position

            self.add_key_event(key, load_saved_camera_position)
            self._saved_camera_keys.add(key)

    def clear_camera_positions(self) -> None:
        """Clear all camera positions."""
        if self.saved_cameras_tool_bar is not None:
            for action in self.saved_cameras_tool_bar.actions():
                if action.text() not in [SAVE_CAM_BUTTON_TEXT, CLEAR_CAMS_BUTTON_TEXT]:
                    self.saved_cameras_tool_bar.removeAction(action)
        # The number-key shortcuts stay bound but find nothing to load.
        self._saved_camera_key_positions.clear()
        self.saved_camera_positions = []

    def _add_action(self, tool_bar: QToolBar, key: str, method: Any) -> QAction:  # noqa: ANN401
        action = QAction(key, self.app_window)
        action.triggered.connect(method)
        tool_bar.addAction(action)
        return action

    def add_toolbars(self) -> None:
        """Add the toolbars."""
        # Camera toolbar
        self.default_camera_tool_bar = self.app_window.addToolBar("Camera Position")

        def _view_vector(*args: Any) -> None:  # noqa: ANN401
            return self.view_vector(*args)

        cvec_setters = {
            # Viewing vector then view up vector
            "Top (-Z)": lambda: _view_vector((0, 0, 1), (0, 1, 0)),
            "Bottom (+Z)": lambda: _view_vector((0, 0, -1), (0, 1, 0)),
            "Front (-Y)": lambda: _view_vector((0, 1, 0), (0, 0, 1)),
            "Back (+Y)": lambda: _view_vector((0, -1, 0), (0, 0, 1)),
            "Left (-X)": lambda: _view_vector((1, 0, 0), (0, 0, 1)),
            "Right (+X)": lambda: _view_vector((-1, 0, 0), (0, 0, 1)),
            "Isometric": lambda: _view_vector((1, 1, 1), (0, 0, 1)),
        }
        for key, method in cvec_setters.items():
            self._view_action = self._add_action(self.default_camera_tool_bar, key, method)
        self._add_action(self.default_camera_tool_bar, "Reset", self.reset_camera)

        # Saved camera locations toolbar
        self.saved_camera_positions = []
        self.saved_cameras_tool_bar = self.app_window.addToolBar("Saved Camera Positions")

        self._add_action(self.saved_cameras_tool_bar, SAVE_CAM_BUTTON_TEXT, self.save_camera_position)
        self._add_action(
            self.saved_cameras_tool_bar,
            CLEAR_CAMS_BUTTON_TEXT,
            self.clear_camera_positions,
        )

    def add_menu_bar(self) -> None:
        """Add the main menu bar."""
        self.main_menu = _create_menu_bar(parent=self.app_window)
        self.app_window.signal_close.connect(self.main_menu.clear)

        file_menu = self.main_menu.addMenu("File")
        file_menu.addAction("Take Screenshot", self._qt_screenshot)
        file_menu.addAction("Export as VTKjs scene", self._qt_export_vtkjs)
        file_menu.addSeparator()
        # member variable for testing only
        self._menu_close_action = file_menu.addAction("Exit", self.app_window.close)

        view_menu = self.main_menu.addMenu("View")
        self._edl_action = view_menu.addAction("Toggle Eye Dome Lighting", self._toggle_edl)
        view_menu.addAction("Scale Axes", self.scale_axes_dialog)
        view_menu.addAction("Clear All", self.clear)

        tool_menu = self.main_menu.addMenu("Tools")
        tool_menu.addAction("Enable Cell Picking (through)", self.enable_cell_picking)
        tool_menu.addAction(
            "Enable Cell Picking (visible)",
            lambda: self.enable_cell_picking(through=False),
        )

        cam_menu = view_menu.addMenu("Camera")
        self._parallel_projection_action = cam_menu.addAction("Toggle Parallel Projection", self._toggle_parallel_projection)

        view_menu.addSeparator()
        # Orientation marker
        orien_menu = view_menu.addMenu("Orientation Marker")
        orien_menu.addAction("Show All", self.show_axes_all)
        orien_menu.addAction("Hide All", self.hide_axes_all)
        # Bounds axes
        axes_menu = view_menu.addMenu("Bounds Axes")
        axes_menu.addAction("Add Bounds Axes (front)", self.show_bounds)
        axes_menu.addAction("Add Bounds Grid (back)", self.show_grid)
        axes_menu.addAction("Add Bounding Box", self.add_bounding_box)
        axes_menu.addSeparator()
        axes_menu.addAction("Remove Bounding Box", self.remove_bounding_box)
        axes_menu.addAction("Remove Bounds", self.remove_bounds_axes)

        # A final separator to separate OS options
        view_menu.addSeparator()

    def add_editor(self) -> None:
        """
        Add the editor.

        If the plotter has a menu bar (``menu_bar=True``), an "Editor" action
        is added to it. Without a menu bar, the editor is still created and
        can be shown programmatically with ``plotter.editor.toggle()``.
        """
        self.editor = Editor(parent=self.app_window, renderers=self.renderers)
        if self.main_menu is not None:
            self._editor_action = self.main_menu.addAction("Editor", self.editor.toggle)
        self.app_window.signal_close.connect(self.editor.close)


class MultiPlotter:
    """
    Qt interactive plotter.

    Multi plotter for pyvista that allows to maintain an
    interactive window with multiple plotters without
    blocking the main python thread.

    .. note::
        ``MultiPlotter`` is deprecated and will be removed in 0.14. Use
        ``BackgroundPlotter`` with its ``shape`` argument instead, or embed
        multiple ``QtInteractor`` instances directly in your own ``QLayout``
        for full control.

    Parameters
    ----------
    app : optional
        Creates a `QApplication` if left as `None`.
    nrows : int
        Number of rows. Defaults to 1.
    ncols : int
        Number of columns. Defaults to 1.
    show : bool
        Show the plotting window.  If ``False``, show this window by
        running ``show()``
    window_size : tuple, optional
        Window size in pixels.  Defaults to ``[1024, 768]``
    off_screen : bool, optional
        Renders off screen when True.  Useful for automated
        screenshots or debug testing.

    """

    def __init__(  # noqa: PLR0913
        self,
        app: QApplication | None = None,
        nrows: int = 1,
        ncols: int = 1,
        show: bool = True,  # noqa: FBT001, FBT002
        window_size: tuple[int, int] | None = None,
        title: str | None = None,
        off_screen: bool | None = None,  # noqa: FBT001
        **kwargs: Any,  # noqa: ANN401
    ) -> None:
        """Initialize the multi plotter."""
        warnings.warn(
            "MultiPlotter is deprecated and will be removed in 0.14. Use "
            "BackgroundPlotter with its `shape` argument instead, or embed "
            "multiple QtInteractor instances directly in your own QLayout "
            "for full control.",
            FutureWarning,
            stacklevel=2,
        )
        _check_type(app, "app", [QApplication, type(None)])
        _check_type(nrows, "nrows", [int])
        _check_type(ncols, "ncols", [int])
        _check_type(show, "show", [bool])
        _check_type(window_size, "window_size", [tuple, list, type(None)])
        _check_type(title, "title", [str, type(None)])
        _check_type(off_screen, "off_screen", [bool, type(None)])
        self.ipython = _setup_ipython()
        self.app = _setup_application(app)
        self.off_screen = _setup_off_screen(off_screen)
        self._nrows = nrows
        self._ncols = ncols
        self._window = MainWindow(title=title, size=window_size)
        self._central_widget = QWidget(parent=self._window)
        self._layout = QGridLayout()
        self._plotter = None
        self._plotters = [None] * (self._nrows * self._ncols)
        kwargs.update(show=False)  # only show main window
        kwargs.update(allow_quit_keypress=False)  # dynamic removal is not supported
        for row in range(self._nrows):
            for col in range(self._ncols):
                self._plotter = BackgroundPlotter(off_screen=self.off_screen, **kwargs)
                self._window.signal_close.connect(self._plotter.close)
                self.__setitem__((row, col), self._plotter)
                self._layout.addWidget(self._plotter.app_window, row, col)
        self._central_widget.setLayout(self._layout)
        self._window.setCentralWidget(self._central_widget)
        if show:
            self.show()

    def show(self) -> None:
        """Show the multi plotter."""
        if not self.off_screen:
            self._window.show()

    def close(self) -> None:
        """Close the multi plotter."""
        self._window.close()

    def __setitem__(self, idx: tuple[int, int], plotter: Any) -> None:  # noqa: ANN401
        """
        Set a valid plotter in the grid.

        Parameters
        ----------
        idx : tuple
            The index of the plotter to select. It can either
            be an integer or a tuple ``(row, col)``.
        plotter : BackgroundPlotter
            The plotter to set.

        """
        row, col = idx
        self._plotters[row * self._ncols + col] = plotter

    def __getitem__(self, idx: tuple[int, int]) -> BackgroundPlotter | None:
        """
        Get a valid plotter in the grid.

        Parameters
        ----------
        idx : tuple
            The index of the plotter to select. It can either
            be an integer or a tuple ``(row, col)``.

        Returns
        -------
        plotter : BackgroundPlotter
            The selected plotter.

        """
        row, col = idx
        self._plotter = self._plotters[row * self._ncols + col]
        return self._plotter


class _FakeEventHandler:
    def _noop(self, *args: tuple, **kwargs: dict) -> None:
        pass

    SetDPI = EnterEvent = MouseMoveEvent = LeaveEvent = SetSize = _noop
    SetEventInformation = ConfigureEvent = SetEventInformationFlipY = _noop
    KeyReleaseEvent = CharEvent = _noop
