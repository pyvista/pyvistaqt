"""
FBO-based QVTKRenderWindowInteractor (rendering core).

A Python translation of VTK's C++ ``QVTKOpenGLNativeWidget`` +
``QVTKRenderWindowAdapter`` (GUISupport/Qt, BSD-3-Clause): a ``QOpenGLWidget``
that drives a ``vtkGenericOpenGLRenderWindow`` rendering into Qt-managed
framebuffer objects. No native window handle is ever passed to VTK, so the
widget is display-server agnostic and works natively on Wayland (gh-445).

Key design points mirrored from the C++ adapter:

- VTK never owns the GL context. ``WindowMakeCurrentEvent`` is serviced with
  ``QOpenGLContext.makeCurrent(surface)`` -- deliberately *not*
  ``QOpenGLWidget.makeCurrent()``, which also rebinds the widget's backing
  framebuffer and would corrupt VTK's framebuffer bindings mid-render.
- With ``SwapBuffers`` on, ``vtkOpenGLRenderWindow::Frame()`` resolves the
  frame into VTK's *display* framebuffer; ``FrameBlitModeToNoBlit`` only stops
  VTK from blitting it anywhere further. ``paintGL`` then blits the display
  framebuffer into the widget's default FBO (``BlitDisplayFramebuffer``), and
  clears the target's alpha to 1 so the compositor does not blend the window
  with whatever is behind it (Mesa/macOS; see paraview/paraview#17159).
- ``vtkRenderWindow.Render()`` may be called from anywhere (pyvistaqt's render
  timer and ``BasePlotter`` do this): the render happens immediately into
  VTK's FBOs and ``WindowFrameEvent`` schedules a repaint that blits the
  result into the widget's framebuffer.
- ``vtkGenericOpenGLRenderWindow::Render()`` resets VTK's OpenGL state cache
  and silently skips rendering unless ``IsCurrent()`` is true, so the
  make-current/is-current observers are correctness-critical.
- Deliberate divergence from the C++ widget: raw-GL *query* methods such as
  ``ReportCapabilities()`` work before the widget is realized (MNE queries the
  GPU on a not-yet-shown plotter; the old native-window interactor supported
  this by creating its GLX context on demand). Pre-realization
  ``WindowMakeCurrentEvent`` is serviced by a throwaway offscreen context and
  VTK's process-global GL symbols are loaded via a throwaway window, while
  ``IsCurrent()`` stays False so no VTK *rendering* (and hence no GL resource
  creation) can happen against that context.

Hard-won invariants (each was found by debugging a real failure; violating any
of them produces symptoms that are far removed from the cause):

1. Service ``WindowMakeCurrentEvent`` with ``QOpenGLContext.makeCurrent`` on
   the surface captured in ``initializeGL`` -- never with
   ``QOpenGLWidget.makeCurrent()``. The widget variant also binds the widget's
   backing framebuffer *every call*, which corrupts VTK's framebuffer-binding
   bookkeeping mid-render. Because ``vtkGenericOpenGLRenderWindow::Render()``
   silently skips rendering (TRACE log only) when ``IsCurrent()`` is false,
   the corruption manifests as stale/garbled frames and mutually inconsistent
   pixel readbacks rather than an error.
2. The GL surface format must be installed process-wide with
   ``QSurfaceFormat.setDefaultFormat()`` *before the top-level window is
   created* -- a per-widget ``setFormat()`` makes the widget's context
   incompatible with the top-level window's share context on Wayland and the
   widget composites black (reproducible with a plain magenta-clearing
   ``QOpenGLWidget``; the format *content* is irrelevant). Setting the default
   in ``__init__`` also covers applications that created the ``QApplication``
   themselves. ``__init__`` installs our format only when the current default
   is not already usable by VTK (``_is_suitable_format``: desktop OpenGL, core
   profile, >= 3.2), so a host application's own suitable default (sample
   count, buffer sizes, newer version) is left alone. Our format additionally
   requests desktop OpenGL explicitly, since Wayland/EGL may otherwise return
   a GLES context whose GLSL rejects VTK's ``#version 150`` shaders.
3. ``paintGL`` may skip the VTK render only for the paint that a finished
   render's ``WindowFrameEvent`` scheduled (``_cb_frame``), whose frame just
   needs blitting; C++ ``QVTKOpenGLNativeWidget::paintGL`` does the same.
   Every other paint must render: pyvista mutates the scene (cameras, actors)
   without asking the widget to repaint, so a skipped render blits a stale
   frame (caught by ``test_background_plotting_plots``: the last-active
   subplot showed a pre-``camera.zoom`` frame). Qt merges paint requests, so
   "scheduled by ``_cb_frame``" cannot be read off the paint itself, so
   everything else that can lead to a paint marks the frame stale:
   ``update()`` and ``repaint()`` (``_cb_frame`` bypasses the override;
   otherwise a scene change followed by ``update()`` before the event loop
   runs is merged into the pending blit and shows up one render late,
   gh-876), ``grab()`` and ``grabFramebuffer()`` (a caller asking for a
   picture wants the current scene), ``showEvent`` (the scene may have
   changed while hidden), ``resizeGL`` (the frame has the old size), and
   ``initializeGL`` (a new context, e.g. after moving the widget to another
   top-level window, does not have VTK's framebuffers to blit from).
   ``grab()`` of a *parent* widget paints this one from C++ and cannot be
   intercepted, so it shows the pending frame.
4. Never call ``QWidget.screen()``: the Python binding can end up owning the
   returned application-global ``QScreen``, and a later garbage collection
   then deletes it, crashing much later inside an unrelated
   ``QMainWindow()`` construction (``QScreen::virtualSiblings`` use after
   free). VTK only needs the screen size for fullscreen render windows, which
   do not apply to an embedded widget, so ``SetScreenSize`` is simply not
   called.
5. GL resource teardown must happen with our context current. The
   ``aboutToBeDestroyed`` slot makes the context current itself (Qt's
   canonical cleanup pattern) before ``Finalize``; ``closeEvent`` must *not*
   call ``QOpenGLWidget.makeCurrent()`` because it can run while the parent
   window is being destroyed (via the ``destroyed`` -> ``close`` connection),
   and ``Finalize`` already drives ``MakeCurrent`` through the observer.
   Freeing GL objects against the wrong context is driver heap corruption
   that, like (4), crashes at a distance.
6. Ignore ``WindowMakeCurrentEvent`` off the GUI thread. A ``QOpenGLContext``
   belongs to the thread that created it, and Qt answers a cross-thread
   ``makeCurrent`` with ``qFatal`` -- an abort no caller can catch. The
   native-window widget this replaces let VTK own the context, so its
   ``MakeCurrent`` was a plain GLX/EGL call and rendering from a worker (a
   background loader calling ``add_actor``) worked. Skipping is safe:
   ``currentContext()`` is per-thread, so ``IsCurrent()`` already reports
   False there and VTK skips the GL work, exactly as before the widget is
   realized. The GUI thread draws the change on the next paint. This buys
   Linux and Windows only: on macOS VTK's render path segfaults off the main
   thread whatever we do here, so the guard removes Qt's abort and nothing
   more.
7. Never hold the surface wrapper past the surface's deletion. The surface
   has to be cached: Qt's ``QOpenGLWidgetPrivate::reset()`` calls
   ``doneCurrent()`` before deleting the context, so ``context().surface()``
   is already None in ``aboutToBeDestroyed``. But it is a Qt-owned
   ``QOffscreenSurface`` returned through a ``QSurface *`` (``QSurface`` is not
   a ``QObject``), and PySide never learns of its deletion. The wrapper stays
   "valid", stays in the binding's address-to-wrapper map, and is returned for
   whatever C++ object Qt later allocates at that address (e.g.
   ``QWidget.layout()`` returning a ``QOffscreenSurface``). The
   ``aboutToBeDestroyed`` slot does not always run (see ``_forget_context``),
   so the context's ``destroyed`` signal also drops the reference. Qt deletes
   the surface right after the context, so it is still alive at that point.

Known platform limitation (macOS, hard-won but not fixable here):

8. On macOS >= 26 ("Tahoe"), Qt >= 6.10 disables OpenGL process-wide when the
   context would use the Apple *software* renderer, because NSOpenGLContext
   crashes in ``flushBuffer``/``setView:`` there (qtbase commit a9ca1aef2291).
   Qt warns ``QOpenGLWidget is not supported on this platform.`` and the
   widget is not composited: it shows its background, as does ``grab()``.
   Qt 6.11.1 and 6.12.0 still realize it from ``resizeEvent`` with a context
   that only works offscreen (``grabFramebuffer`` and VTK readbacks are
   right), which Qt also keeps across a move to another window. This hits
   macOS VMs without GPU acceleration, e.g. GitHub Actions arm64 runners. Where a software context *is* still handed out (e.g. Qt
   6.11 on the same VMs, or macOS < 26), the arm64 software renderer draws
   with a corrupted view transform (roughly 2x-magnified/shifted subplots).
   C++ ``QVTKOpenGLNativeWidget`` shares this limitation; the previously
   vendored native-window interactor did not, because VTK's own
   ``NSOpenGLContext`` usage avoids the crashing calls. Real (non-VM) Apple
   GPUs are unaffected. Tests must skip pixel assertions in these
   environments (see ``test_background_plotting_plots``).
"""

from collections.abc import Callable
import contextlib
import ctypes
import functools
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import cast
import warnings
import weakref

from qtpy.QtCore import QEvent
from qtpy.QtCore import QRect
from qtpy.QtCore import QSize
from qtpy.QtCore import Qt
from qtpy.QtCore import QThread
from qtpy.QtCore import QTimer
from qtpy.QtGui import QOffscreenSurface
from qtpy.QtGui import QOpenGLContext
from qtpy.QtGui import QSurfaceFormat
from qtpy.QtWidgets import QApplication
from qtpy.QtWidgets import QSizePolicy

# These VTK objects cross the PyVista boundary, so they must come from the
# backend selected by PyVista rather than directly from stock ``vtkmodules``.
from pyvistaqt import _vtk
from pyvistaqt._vtk import vtkGenericRenderWindowInteractor

try:
    vtkGenericOpenGLRenderWindow = _vtk.vtkGenericOpenGLRenderWindow  # noqa: N816
except AttributeError as error:
    msg = f"The selected VTK backend {_vtk.VTK_BACKEND!r} does not provide vtkGenericOpenGLRenderWindow, which pyvistaqt requires."
    raise ImportError(msg) from error

if TYPE_CHECKING:
    # A type checker has to see one concrete QOpenGLWidget: resolving it
    # through the try/except below leaves the name unresolved, every method
    # on it becomes Unknown, and the checks that depend on knowing the base
    # class quietly stop running.
    from qtpy.QtOpenGLWidgets import QOpenGLWidget
else:
    try:
        from qtpy.QtOpenGLWidgets import QOpenGLWidget
    except ImportError:
        # Qt 5 keeps QOpenGLWidget in QtWidgets, and qtpy raises
        # QtBindingMissingModuleError (an ImportError) for QtOpenGLWidgets.
        from qtpy.QtWidgets import QOpenGLWidget

# The VTK commit (https://gitlab.kitware.com/vtk/vtk) whose versions of the
# files below this translation reflects. .github/scripts/check_vtk_upstream.py
# parses both assignments without importing this module (keep them literal)
# and a weekly workflow opens an issue when VTK's master has commits to these
# files that are not ancestors of this commit. To resolve it, port the changes,
# set this to the newest VTK master commit whose changes are now reflected
# here, and close the issue.
_VTK_UPSTREAM_COMMIT = "42ced431d31e759194ad60dd9cfe0fd459a76674"
_VTK_UPSTREAM_FILES = (
    "GUISupport/Qt/QVTKOpenGLNativeWidget.h",
    "GUISupport/Qt/QVTKOpenGLNativeWidget.cxx",
    "GUISupport/Qt/QVTKRenderWindowAdapter.h",
    "GUISupport/Qt/QVTKRenderWindowAdapter.cxx",
    # cursor map, input events and keysym tables
    "Wrapping/Python/vtkmodules/qt/QVTKRenderWindowInteractor.py",
)

# OpenGL enums (PyOpenGL is not a dependency).
GL_READ_FRAMEBUFFER = 0x8CA8
GL_DRAW_FRAMEBUFFER = 0x8CA9
GL_COLOR_ATTACHMENT0 = 0x8CE0
GL_SCISSOR_TEST = 0x0C11
GL_COLOR_BUFFER_BIT = 0x00004000
GL_LINEAR = 0x2601
GL_DEPTH_TEST = 0x0B71
GL_LEQUAL = 0x0203


def _forget_widget_context(widget_ref, *_args):
    """Drop a widget's context and surface wrappers once Qt deletes its context (invariant 7)."""
    widget = widget_ref()
    if widget is not None:
        widget._forget_context()  # noqa: SLF001


def _default_format() -> QSurfaceFormat:
    """Desktop-GL 3.2 core format (QVTKRenderWindowAdapter::defaultFormat)."""
    fmt = QSurfaceFormat()
    # Explicitly request desktop OpenGL: on Wayland/EGL Qt may otherwise hand
    # back a GLES context, whose GLSL rejects VTK's ``#version 150`` shaders.
    fmt.setRenderableType(QSurfaceFormat.RenderableType.OpenGL)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setVersion(3, 2)
    fmt.setSwapBehavior(QSurfaceFormat.SwapBehavior.DoubleBuffer)
    fmt.setRedBufferSize(8)
    fmt.setGreenBufferSize(8)
    fmt.setBlueBufferSize(8)
    fmt.setDepthBufferSize(8)
    fmt.setAlphaBufferSize(8)
    fmt.setStencilBufferSize(0)
    fmt.setSamples(0)  # MSAA happens in VTK's FBOs, not the Qt context
    return fmt


def _is_suitable_format(fmt: QSurfaceFormat) -> bool:
    """
    Return whether VTK can render with contexts created from ``fmt``.

    VTK needs desktop OpenGL requested explicitly (``DefaultRenderableType``,
    which a fresh default format reports, may give GLES on Wayland/EGL), the
    core profile, and version 3.2 or newer.
    """
    return (
        fmt.renderableType() == QSurfaceFormat.RenderableType.OpenGL
        and fmt.profile() == QSurfaceFormat.OpenGLContextProfile.CoreProfile
        and (fmt.majorVersion(), fmt.minorVersion()) >= (3, 2)
    )


class _GLAPI:
    """
    Raw OpenGL entry points resolved through ``QOpenGLContext.getProcAddress``.

    PyQt6 wraps neither ``QOpenGLContext.functions()``/``extraFunctions()`` nor
    the ``QOpenGLFunctions`` classes, so the few raw GL calls the blit needs are
    resolved through the context (whose loader handles wgl/glX/egl per
    platform) and called via ctypes. The context must be current both when
    resolving and when calling.
    """

    # filled in by __init__ from _SIGNATURES via setattr
    glBindFramebuffer: Callable[..., Any]
    glDrawBuffers: Callable[..., Any]
    glIsEnabled: Callable[..., Any]
    glEnable: Callable[..., Any]
    glDisable: Callable[..., Any]
    glColorMask: Callable[..., Any]
    glClearColor: Callable[..., Any]
    glViewport: Callable[..., Any]
    glClear: Callable[..., Any]

    _SIGNATURES: ClassVar[dict[str, tuple]] = {
        "glBindFramebuffer": (None, ctypes.c_uint, ctypes.c_uint),
        "glDrawBuffers": (None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
        "glIsEnabled": (ctypes.c_ubyte, ctypes.c_uint),
        "glEnable": (None, ctypes.c_uint),
        "glDisable": (None, ctypes.c_uint),
        "glColorMask": (None, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte),
        "glClearColor": (None, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float),
        "glViewport": (None, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int),
        "glClear": (None, ctypes.c_uint),
    }

    def __init__(self, ctx):
        for name, (res, *args) in self._SIGNATURES.items():
            ptr = ctx.getProcAddress(name.encode())
            addr = int(ptr) if ptr is not None else 0
            if addr == 0:  # all of these are core in any GL >= 3.0 context
                msg = f"could not resolve OpenGL function {name!r}"
                raise RuntimeError(msg)
            setattr(self, name, ctypes.CFUNCTYPE(res, *args)(addr))

    def draw_buffer_attachment0(self):
        """glDrawBuffers(1, [GL_COLOR_ATTACHMENT0])."""
        bufs = (ctypes.c_uint * 1)(GL_COLOR_ATTACHMENT0)
        self.glDrawBuffers(1, bufs)


def _get_event_pos(ev):
    try:  # Qt6+
        return ev.position().x(), ev.position().y()
    except AttributeError:  # Qt5
        return ev.x(), ev.y()


def _device_size(width, height, dpr):
    """
    Return a widget size in device pixels, as Qt sizes the widget's framebuffer.

    C++ parity (``QSize * dpr``): Qt rounds halves up where Python's ``round``
    rounds them to even, which at a fractional scale left the render a pixel
    short of the framebuffer, and its top row or right column black.
    """
    size = QSize(width, height) * dpr
    return max(1, size.width()), max(1, size.height())


class QVTKRenderWindowInteractor(QOpenGLWidget):
    """A ``QOpenGLWidget`` housing a ``vtkGenericOpenGLRenderWindow``."""

    # Map between VTK and Qt cursors.
    _CURSOR_MAP: ClassVar[dict[int, Qt.CursorShape]] = {
        0: Qt.CursorShape.ArrowCursor,  # VTK_CURSOR_DEFAULT
        1: Qt.CursorShape.ArrowCursor,  # VTK_CURSOR_ARROW
        2: Qt.CursorShape.SizeBDiagCursor,  # VTK_CURSOR_SIZENE
        3: Qt.CursorShape.SizeFDiagCursor,  # VTK_CURSOR_SIZENWSE
        4: Qt.CursorShape.SizeBDiagCursor,  # VTK_CURSOR_SIZESW
        5: Qt.CursorShape.SizeFDiagCursor,  # VTK_CURSOR_SIZESE
        6: Qt.CursorShape.SizeVerCursor,  # VTK_CURSOR_SIZENS
        7: Qt.CursorShape.SizeHorCursor,  # VTK_CURSOR_SIZEWE
        8: Qt.CursorShape.SizeAllCursor,  # VTK_CURSOR_SIZEALL
        9: Qt.CursorShape.PointingHandCursor,  # VTK_CURSOR_HAND
        10: Qt.CursorShape.CrossCursor,  # VTK_CURSOR_CROSSHAIR
        12: Qt.CursorShape.IBeamCursor,  # VTK_CURSOR_IBEAM
        13: Qt.CursorShape.WaitCursor,  # VTK_CURSOR_WAIT
        14: Qt.CursorShape.BusyCursor,  # VTK_CURSOR_PROGRESS
        15: Qt.CursorShape.ForbiddenCursor,  # VTK_CURSOR_NOTALLOWED
    }

    def __init__(self, parent=None, **kw):
        """Initialize the widget and its render window (``rw``/``iren``/``wflags``/``stereo`` kwargs)."""
        # The GL format must be set as the process-wide default: a per-widget
        # ``setFormat`` makes the widget's context incompatible with the
        # top-level window's share context on Wayland and the widget then
        # composites black (verified: even a plain magenta-clearing
        # QOpenGLWidget breaks with per-widget setFormat there). Setting the
        # default is effective as long as the top-level window has not been
        # created yet, so this works even when the user already made the
        # QApplication. Same requirement as C++ QVTKOpenGLNativeWidget. A
        # default the application already chose is kept if VTK can use it.
        if not _is_suitable_format(QSurfaceFormat.defaultFormat()):
            QSurfaceFormat.setDefaultFormat(_default_format())
        if kw.get("stereo"):
            # The widget renders into Qt-managed FBOs, which have no
            # quad-buffer (left/right back buffer) stereo path.
            warnings.warn(
                "stereo is not supported by this widget and is ignored; use the plotter's enable_stereo_render() for anaglyph stereo instead",
                UserWarning,
                stacklevel=2,
            )
        wflags = kw.get("wflags")
        if wflags is None:
            QOpenGLWidget.__init__(self, parent)
        else:
            QOpenGLWidget.__init__(self, parent, wflags)
        self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.NoPartialUpdate)
        self.setMouseTracking(True)  # get all mouse events
        self._dpr = None  # device pixel ratio VTK was last sized for
        self.resized.connect(self._sync_dpr)
        self.setFocusPolicy(Qt.FocusPolicy.WheelFocus)
        self.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding))

        rw = kw.get("rw")
        self._RenderWindow = rw if rw is not None else vtkGenericOpenGLRenderWindow()
        self._RenderWindow.SetReadyForRendering(False)
        self._RenderWindow.SetFrameBlitModeToNoBlit()

        iren = kw.get("iren")
        self._Iren = iren if iren is not None else vtkGenericRenderWindowInteractor()
        # SetRenderWindow also does RenderWindow.SetInteractor(iren)
        self._Iren.SetRenderWindow(self._RenderWindow)

        # Captured in initializeGL; used to service WindowMakeCurrentEvent.
        self._ctx = None
        self._surface = None
        self._gl = None
        self._in_paint = False  # C++ InPaint
        self._frame_fresh = False  # VTK's framebuffer holds a frame not yet blitted
        # Lazy offscreen (context, surface) servicing GL queries before the
        # widget is realized; dropped as soon as initializeGL runs. Creation
        # is disallowed during teardown: Finalize on a never-realized window
        # still fires MakeCurrent (ReleaseGraphicsResources -> PushContext),
        # and creating a GL context while the application is dying is unsafe.
        self._fallback = None
        self._fallback_allowed = True
        self._torn_down = False  # closed: no new observers, no realizing

        # input-event state (ported from VTK's QVTKRenderWindowInteractor.py)
        self._active_button = Qt.MouseButton.NoButton
        self._save_x = 0
        self._save_y = 0
        self._save_modifiers = Qt.KeyboardModifier.NoModifier
        self._wheel_delta = 0

        # VTK interactor timers (vtkGenericRenderWindowInteractor delegates).
        self._Timer = QTimer(self)
        self._Timer.timeout.connect(self.TimerEvent)
        self._vtk_observers = []
        self._add_observers()

        # If we've a parent, it does not close the child when closed.
        # Connect the parent's destroyed signal to this widget's close
        # slot for proper cleanup of VTK objects.
        self._closing_parent = None
        self._follow_parent()

    def _follow_parent(self):
        """Close with the current parent, not one the widget has since left."""
        old = self._closing_parent() if self._closing_parent is not None else None
        if old is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                old.destroyed.disconnect(self.close)
        qparent = self.parent()
        self._closing_parent = None if qparent is None else weakref.ref(qparent)
        if qparent is not None:
            qparent.destroyed.connect(self.close, Qt.ConnectionType.DirectConnection)

    def changeEvent(self, evt):
        # C++ construction sets the first parent before this override is live
        if evt.type() == QEvent.Type.ParentChange and "_closing_parent" in self.__dict__:
            self._follow_parent()
        super().changeEvent(evt)

    # ---- render-window observers (QVTKRenderWindowAdapter) -------------------
    def _add_observers(self):
        """
        Observe the render window and interactor.

        Track (subject, tag) pairs so teardown can remove the observers: VTK
        holds a C++-side strong reference to each bound method, which pins the
        widget (invisibly to Python's GC) for as long as the subject lives --
        a leak whenever anything (e.g. a trame export) keeps the render window
        alive past close.
        """
        for obj, event, handler in (
            (self._RenderWindow, "WindowMakeCurrentEvent", self._cb_make_current),
            (self._RenderWindow, "WindowIsCurrentEvent", self._cb_is_current),
            (self._RenderWindow, "WindowFrameEvent", self._cb_frame),
            (self._RenderWindow, "CursorChangedEvent", self.CursorChangedEvent),
            (self._Iren, "CreateTimerEvent", self.CreateTimer),
            (self._Iren, "DestroyTimerEvent", self.DestroyTimer),
        ):
            self._vtk_observers.append((obj, obj.AddObserver(event, handler)))  # ty: ignore[invalid-argument-type]

    def _cb_make_current(self, obj, evt):
        """Make VTK's context current WITHOUT touching framebuffer bindings."""
        app = QApplication.instance()
        if app is not None and QThread.currentThread() is not app.thread():
            return  # see invariant 6
        if self._ctx is not None and self._surface is not None:
            try:
                self._ctx.makeCurrent(self._surface)
            except RuntimeError:  # C++ context already deleted (PySide/PyQt)
                self._forget_context()
            return
        # Before initializeGL there is no widget context, but raw-GL query
        # methods like ReportCapabilities() (MakeCurrent + glGetString) were
        # long supported on a not-yet-shown widget and segfault without a
        # current context. Service them with a throwaway offscreen context.
        # IsCurrent() stays False (it compares against the widget context),
        # so VTK render paths still skip -- no GL *resources* are ever
        # created against this context.
        if self._fallback is None:
            if not self._fallback_allowed:
                return
            ctx = QOpenGLContext()
            ctx.setFormat(_default_format())
            surface = QOffscreenSurface()
            surface.setFormat(_default_format())
            surface.create()
            if not ctx.create() or not surface.isValid():
                return  # no GL at all (e.g. macOS software-GL VMs)
            if not ctx.makeCurrent(surface):
                return
            self._fallback = (ctx, surface)
            # A current context is not enough: VTK calls GL through its own
            # process-global glad pointers, unloaded until some window runs
            # OpenGLInitContext. Load them via a throwaway window so the real
            # one stays uninitialized until initializeGL.
            tmp = vtkGenericOpenGLRenderWindow()
            self._set_symbol_loader(tmp)
            tmp.OpenGLInitContext()
            return  # the fallback context is already current
        try:
            self._fallback[0].makeCurrent(self._fallback[1])
        except RuntimeError:
            # The binding deleted the context or surface: both are
            # Python-owned and parentless, and PySide deletes such objects at
            # interpreter exit, possibly before the window whose deletion
            # drives Finalize here (gh-881). Nothing GL-side refers to them.
            self._drop_fallback_context()

    def _drop_fallback_context(self):
        self._fallback_allowed = False
        if self._fallback is not None:
            ctx, _surface = self._fallback
            self._fallback = None
            with contextlib.suppress(RuntimeError):  # already deleted (gh-881)
                if QOpenGLContext.currentContext() is ctx:
                    ctx.doneCurrent()

    def _forget_context(self):
        """
        Drop references to a Qt context that has already been destroyed.

        ``aboutToBeDestroyed`` is not guaranteed to reach ``_cleanup_context``:
        when the *parent* window is deleted, the C++ widget and its context go
        first (severing the connection), and only then does the parent's
        ``destroyed`` -> ``close`` connection drive ``Finalize`` through the
        make-current observer, holding a stale wrapper. Forgetting it makes
        ``IsCurrent()`` report False so VTK skips GL work rather than freeing
        its objects against whatever context happens to be current -- which,
        with several widgets alive, would be a sibling's (see invariant 5).
        """
        self._drop_fallback_context()
        self._ctx = None
        self._surface = None
        self._gl = None

    def _ensure_initialized(self):
        """
        Realize the widget offscreen if it has no GL context.

        Rendering APIs (pyvista's ``image``/``screenshot``) must work on a
        widget that has not painted yet (hidden, or shown without the event
        loop running), or whose context Qt destroyed when it moved to another
        top-level window that has not painted it yet.
        ``QOpenGLWidget.grabFramebuffer`` is Qt's supported way to force
        initializeGL/paintGL without an exposed window; the old native-window
        interactor got this for free by creating its GL context on demand.
        """
        if self._ctx is None and not self._torn_down:
            with contextlib.suppress(Exception):
                self.grabFramebuffer()

    def _cb_is_current(self, obj, evt):
        # The bool* calldata is not reachable from Python; write the answer
        # into the member the event reads back via SetIsCurrent.
        rw = self._RenderWindow
        if rw is None:
            return
        cur = QOpenGLContext.currentContext()
        rw.SetIsCurrent(self._ctx is not None and cur is self._ctx)

    def _cb_frame(self, obj, evt):
        """Schedule the blit of a just-finished VTK render to the widget."""
        rw = self._RenderWindow
        if rw is None:
            return
        if rw.GetDoubleBuffer() and not rw.GetSwapBuffers():
            # rendered to the back buffer only: not meant to be shown yet
            return
        if not self._in_paint:
            # The paint this schedules only has to show the frame VTK just
            # rendered, not render it a second time.
            self._frame_fresh = self._ctx is not None
            # not self.update(), which would mark the frame stale again
            QOpenGLWidget.update(self)

    def _set_symbol_loader(self, rw):
        """Point VTK's GL loader at the platform's getProcAddress."""
        with contextlib.suppress(Exception):
            app = cast("QApplication | None", QApplication.instance())
            if app is None:
                return
            pname = app.platformName()
            if pname.startswith("wayland"):
                lib = ctypes.CDLL("libEGL.so.1")
                gpa = ctypes.cast(lib.eglGetProcAddress, ctypes.c_void_p).value
            else:
                lib = ctypes.CDLL("libGL.so.1")
                gpa = ctypes.cast(lib.glXGetProcAddressARB, ctypes.c_void_p).value
            rw.SetOpenGLSymbolLoader2(int(gpa or 0), 0)

    # ---- QOpenGLWidget overrides ---------------------------------------------
    def initializeGL(self):
        super().initializeGL()
        # A pending frame lives in the old context's framebuffers (see
        # invariant 3); QVTKRenderWindowAdapter re-arms its render here too.
        self._frame_fresh = False
        rw = self._RenderWindow
        if rw is None:
            return
        self._drop_fallback_context()  # the real context takes over
        if not self._vtk_observers and not self._torn_down:
            # A previous context was destroyed while the widget lives on (it
            # moved to another top-level window): _cleanup_context removed the
            # observers, as it cannot tell this from the widget going away.
            self._add_observers()
        self._ctx = self.context()
        self._surface = self._ctx.surface()
        # See invariant 7. Qt deletes the surface only in reset(), right after
        # the context, so the context's destroyed signal (unlike the surface's,
        # it is always typed as a QObject) drops both while the surface is
        # still alive. A weakref rather than a bound method: the slot must not
        # pin the widget, and PySide can skip bound-method slots of a receiver
        # that is mid-destruction.
        self._ctx.destroyed.connect(functools.partial(_forget_widget_context, weakref.ref(self)))
        self._gl = _GLAPI(self._ctx)
        # Connections die with the context object, so a plain connect cannot
        # duplicate across context re-creation.
        self._ctx.aboutToBeDestroyed.connect(self._cleanup_context)
        # GetInitialized is not wrapped on VTK < 9.3; fall back to always
        # (re-)initializing there, which VTK's internal guards make a no-op.
        get_initialized = getattr(rw, "GetInitialized", None)
        if get_initialized is None or not get_initialized():
            self._set_symbol_loader(rw)
            # Load the GL function pointers before OpenGLInit: on VTK <= 9.5,
            # vtkGenericOpenGLRenderWindow::OpenGLInit resets the GL state
            # cache (raw glGet* calls) BEFORE initializing the context, which
            # segfaults on unloaded function pointers. VTK >= 9.6 initializes
            # the context first itself, and this extra call is then a no-op.
            rw.OpenGLInitContext()
            rw.OpenGLInit()
        # Qt leaves depth testing off and GL_LESS; VTK expects GL_LEQUAL.
        st = rw.GetState()
        st.Reset()
        st.vtkglDepthFunc(GL_LEQUAL)
        st.vtkglEnable(GL_DEPTH_TEST)
        rw.SetForceMaximumHardwareLineWidth(1)
        rw.SetReadyForRendering(True)
        rw.SetOwnContext(0)
        rw.OpenGLInitContext()

    def _remove_observers(self):
        """
        Drop VTK's C++-side references to our bound methods.

        Must run after ``Finalize``: its GL teardown is serviced by the
        make-current/is-current observers. Once removed, the widget is no
        longer pinned by whatever keeps the VTK render window alive.
        """
        observers, self._vtk_observers = self._vtk_observers, []
        for obj, tag in observers:
            obj.RemoveObserver(tag)

    def _cleanup_context(self):
        """Release VTK's GL resources before the Qt context is destroyed."""
        # Qt's canonical aboutToBeDestroyed pattern: the slot itself must make
        # the (still alive) context current before releasing GL resources,
        # otherwise the driver frees objects against whatever context happens
        # to be current -- heap corruption that crashes much later.
        if self._ctx is not None and self._surface is not None:
            with contextlib.suppress(Exception):
                self._ctx.makeCurrent(self._surface)
        rw = self._RenderWindow
        if rw is not None:
            rw.Finalize()
            rw.SetReadyForRendering(False)
        self._remove_observers()
        self._forget_context()

    def _sync_dpr(self):
        # Qt recreates the framebuffer but skips resizeGL when only the device
        # pixel ratio changes, as when the window moves to another screen. Any
        # other time leave VTK's size alone: ``resized`` also fires when a
        # never-shown widget is realized, where a size may have been requested.
        if self._dpr is not None and self._dpr != self.devicePixelRatioF():
            self.resizeGL(self.width(), self.height())

    def resizeGL(self, w, h):
        # QVTKRenderWindowAdapter::resize: VTK works in device pixels.
        rw = self._RenderWindow
        if rw is None:
            return
        dpr = self.devicePixelRatioF()
        self._dpr = dpr
        dw, dh = _device_size(w, h, dpr)
        iren = rw.GetInteractor()
        if iren is not None:
            iren.UpdateSize(dw, dh)
            iren.InvokeEvent("ConfigureEvent")
        else:
            rw.SetSize(dw, dh)
        self._frame_fresh = False  # rendered at the old size
        # NOTE: no self.screen()/SetScreenSize here. VTK only uses the screen
        # size for fullscreen render windows (not applicable to a widget), and
        # PySide's wrapper for QWidget.screen() can end up owning -- and later
        # deleting -- the application's QScreen, crashing on next screen use.
        rw.SetDPI(round(72 * dpr))

    def paintGL(self):
        super().paintGL()
        rw = self._RenderWindow
        if rw is None or not rw.GetReadyForRendering():
            if self._gl is not None:  # no render window: fill with white (C++ parity)
                self._gl.glClearColor(1.0, 1.0, 1.0, 1.0)
                self._gl.glClear(GL_COLOR_BUFFER_BIT)
            return
        st = rw.GetState()
        st.Reset()  # Qt touched GL since the last VTK call: resync the cache
        st.Push()
        st.vtkglDepthFunc(GL_LEQUAL)
        # Like C++ QVTKOpenGLNativeWidget, skip the VTK render when this paint
        # was scheduled by a render that just finished (``_cb_frame``): its
        # frame is already in VTK's framebuffer and only needs the blit below.
        # Any other paint (expose, show, resize, new context, grabs,
        # ``update()``, which mark the frame stale even when Qt merges them
        # with the pending blit; see invariant 3) renders, because pyvista
        # mutates the scene (cameras, actors) without asking the widget to
        # repaint, and a skipped render there would show a stale frame.
        fresh, self._frame_fresh = self._frame_fresh, False
        if not self._in_paint and not fresh:
            self._in_paint = True
            try:
                iren = rw.GetInteractor()
                # A disabled interactor ignores Render(), and an off-screen
                # plotter never enables its interactor.
                if iren is not None and iren.GetEnabled():
                    iren.Render()
                else:
                    rw.Render()
            finally:
                self._in_paint = False
        # Rendering may change the current context (progress events triggering
        # other widgets): restore the widget's context AND backing FBO binding.
        self.makeCurrent()
        rect = QRect(0, 0, *_device_size(self.width(), self.height(), self.devicePixelRatioF()))
        self._blit(self.defaultFramebufferObject(), rect)
        st.Pop()

    def update(self, *args):
        """
        Schedule a repaint that renders the scene.

        A caller asks for this because the scene changed, possibly after a
        render whose blit is still pending, and Qt merges the two requests
        into one paint: mark that render's frame stale (see invariant 3).
        """
        self._frame_fresh = False
        super().update(*args)

    def repaint(self, *args):
        """Repaint now, rendering the scene (see ``update``)."""
        self._frame_fresh = False
        super().repaint(*args)

    def grabFramebuffer(self, *args):
        """Render the scene and return it as an image (see ``update``)."""
        self._frame_fresh = False
        return super().grabFramebuffer(*args)

    def grab(self, *args, **kwargs):
        """
        Render the scene and return it as a pixmap (see ``update``).

        A ``grab()`` of a parent widget paints this one from C++, bypassing
        this override, so it can show a frame that is already stale.
        """
        self._frame_fresh = False
        return super().grab(*args, **kwargs)

    def showEvent(self, evt):
        # The scene may have changed while the widget was hidden, after the
        # render whose blit is pending (see invariant 3).
        self._frame_fresh = False
        super().showEvent(evt)

    # ---- QVTKRenderWindowAdapter::blit + clearAlpha ---------------------------
    def _blit(self, target_id, rect):
        rw = self._RenderWindow
        f = self._gl
        if rw is None or f is None:
            return
        f.glBindFramebuffer(GL_DRAW_FRAMEBUFFER, target_id)
        f.draw_buffer_attachment0()
        scissor = bool(f.glIsEnabled(GL_SCISSOR_TEST))
        if scissor:  # scissor affects glBlitFramebuffer
            rw.GetState().vtkglDisable(GL_SCISSOR_TEST)
            f.glDisable(GL_SCISSOR_TEST)
        w, h = rw.GetSize()
        # Blits VTK's display framebuffer into the currently bound draw FBO;
        # only the read binding is pushed/popped internally.
        rw.BlitDisplayFramebuffer(0, 0, 0, w, h, rect.x(), rect.y(), rect.width(), rect.height(), GL_COLOR_BUFFER_BIT, GL_LINEAR)
        # clearAlpha: alpha < 1 makes compositors blend the window with what is
        # behind it. The raw-GL state dirt is healed by the state Reset that
        # both paintGL and vtkGenericOpenGLRenderWindow::Render perform.
        f.glColorMask(False, False, False, True)
        f.glClearColor(0.0, 0.0, 0.0, 1.0)
        f.glViewport(rect.x(), rect.y(), rect.width(), rect.height())
        f.glClear(GL_COLOR_BUFFER_BIT)
        f.glColorMask(True, True, True, True)
        if scissor:
            rw.GetState().vtkglEnable(GL_SCISSOR_TEST)
            f.glEnable(GL_SCISSOR_TEST)

    # ---- interface expected by QtInteractor / pyvista -------------------------
    def __getattr__(self, item):
        """Behave like the vtkGenericRenderWindowInteractor for unknown attrs."""
        iren = self.__dict__.get("_Iren")
        if iren is not None and hasattr(iren, item):
            return getattr(iren, item)
        # Try every later __getattr__ (e.g. BasePlotter's plugin loader): PyQt's QObject one doesn't chain.
        mro = type(self).__mro__
        for klass in mro[mro.index(QVTKRenderWindowInteractor) + 1 :]:
            getattr_ = klass.__dict__.get("__getattr__")
            if getattr_ is not None:
                with contextlib.suppress(AttributeError):
                    return getattr_.__get__(self, type(self))(item)
        msg = f"{type(self).__name__} has no attribute {item!r}"
        raise AttributeError(msg)

    def GetRenderWindow(self):
        return self._RenderWindow

    def Render(self):
        self.update()

    def Finalize(self):
        rw = self._RenderWindow
        if rw is not None:
            rw.Finalize()

    def CreateTimer(self, obj, evt):
        self._Timer.start(10)

    def DestroyTimer(self, obj, evt):
        self._Timer.stop()
        return 1

    def TimerEvent(self):
        iren = self.__dict__.get("_Iren")
        if iren is not None and hasattr(iren, "TimerEvent"):
            iren.TimerEvent()

    def closeEvent(self, evt):
        # No explicit makeCurrent here: Finalize's GL teardown drives the
        # render window's own MakeCurrent (serviced by _cb_make_current), and
        # QOpenGLWidget.makeCurrent on a widget whose window is being torn
        # down (parent destroyed -> close) is unsafe.
        self._torn_down = True
        self.Finalize()
        self._remove_observers()
        self._drop_fallback_context()

    def close(self):
        result = super().close()  # delivers closeEvent to realized widgets
        # Qt never delivers closeEvent to a widget that was never realized
        # (e.g. constructed with show=False), so tear down here as well; both
        # calls are idempotent.
        self._torn_down = True
        self.Finalize()
        self._remove_observers()
        self._drop_fallback_context()
        return result

    def sizeHint(self):
        return QSize(400, 400)

    # ---- cursor plumbing (from VTK's QVTKRenderWindowInteractor.py) ----------
    def CursorChangedEvent(self, obj, evt):
        """Handle CursorChangedEvent fired by the render window."""
        # Deferred: when the event fires the current cursor is not yet set.
        QTimer.singleShot(0, self.ShowCursor)

    def HideCursor(self):
        self.setCursor(Qt.CursorShape.BlankCursor)

    def ShowCursor(self):
        rw = self._RenderWindow
        if rw is None:
            return
        vtk_cursor = rw.GetCurrentCursor()
        qt_cursor = self._CURSOR_MAP.get(vtk_cursor, Qt.CursorShape.ArrowCursor)
        self.setCursor(qt_cursor)

    # ---- input events (from VTK's QVTKRenderWindowInteractor.py) -------------
    def _GetKeyCharAndKeySym(self, ev):
        """Convert a Qt key event into a char and a vtk keysym."""
        # if there is a char, convert its ASCII code to a VTK keysym
        try:
            key_char = ev.text()[0]
            key_sym = _KEYSYMS_FOR_ASCII[ord(key_char)]
        except IndexError:
            key_char = "\0"
            key_sym = None
        # next, try converting the Qt key code to a VTK keysym
        if key_sym is None:
            key_sym = _KEYSYMS.get(ev.key())
        # use "None" as a fallback
        if key_sym is None:
            key_sym = "None"
        return key_char, key_sym

    def _GetCtrlShift(self, ev):
        ctrl = shift = False
        modifiers = ev.modifiers() if hasattr(ev, "modifiers") else self._save_modifiers
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            shift = True
        if modifiers & Qt.KeyboardModifier.ControlModifier:
            ctrl = True
        return ctrl, shift

    def _setEventInformation(self, x, y, ctrl, shift, key, repeat=0, keysum=None):  # noqa: PLR0913
        # VTK's y axis points up and coordinates are in device pixels.
        scale = self.devicePixelRatioF()
        self._Iren.SetEventInformation(
            round(x * scale),
            round((self.height() - y - 1) * scale),
            ctrl,
            shift,
            key,
            repeat,
            keysum,  # ty: ignore[invalid-argument-type]  # stubs reject None (nullptr is fine)
        )

    def enterEvent(self, ev):
        ctrl, shift = self._GetCtrlShift(ev)
        self._setEventInformation(self._save_x, self._save_y, ctrl, shift, chr(0), 0, None)
        self._Iren.EnterEvent()

    def leaveEvent(self, ev):
        ctrl, shift = self._GetCtrlShift(ev)
        self._setEventInformation(self._save_x, self._save_y, ctrl, shift, chr(0), 0, None)
        self._Iren.LeaveEvent()

    def mousePressEvent(self, ev):
        ctrl, shift = self._GetCtrlShift(ev)
        repeat = 1 if ev.type() == QEvent.Type.MouseButtonDblClick else 0
        x, y = _get_event_pos(ev)
        self._setEventInformation(x, y, ctrl, shift, chr(0), repeat, None)
        self._active_button = ev.button()
        if self._active_button == Qt.MouseButton.LeftButton:
            self._Iren.LeftButtonPressEvent()
        elif self._active_button == Qt.MouseButton.RightButton:
            self._Iren.RightButtonPressEvent()
        elif self._active_button == Qt.MouseButton.MiddleButton:
            self._Iren.MiddleButtonPressEvent()

    def mouseReleaseEvent(self, ev):
        ctrl, shift = self._GetCtrlShift(ev)
        x, y = _get_event_pos(ev)
        self._setEventInformation(x, y, ctrl, shift, chr(0), 0, None)
        if self._active_button == Qt.MouseButton.LeftButton:
            self._Iren.LeftButtonReleaseEvent()
        elif self._active_button == Qt.MouseButton.RightButton:
            self._Iren.RightButtonReleaseEvent()
        elif self._active_button == Qt.MouseButton.MiddleButton:
            self._Iren.MiddleButtonReleaseEvent()

    def mouseMoveEvent(self, ev):
        self._save_modifiers = ev.modifiers()
        x, y = _get_event_pos(ev)
        self._save_x = x
        self._save_y = y
        ctrl, shift = self._GetCtrlShift(ev)
        self._setEventInformation(x, y, ctrl, shift, chr(0), 0, None)
        self._Iren.MouseMoveEvent()

    def keyPressEvent(self, ev):
        key, key_sym = self._GetKeyCharAndKeySym(ev)
        ctrl, shift = self._GetCtrlShift(ev)
        self._setEventInformation(self._save_x, self._save_y, ctrl, shift, key, 0, key_sym)
        self._Iren.KeyPressEvent()
        self._Iren.CharEvent()

    def keyReleaseEvent(self, ev):
        key, key_sym = self._GetKeyCharAndKeySym(ev)
        ctrl, shift = self._GetCtrlShift(ev)
        self._setEventInformation(self._save_x, self._save_y, ctrl, shift, key, 0, key_sym)
        self._Iren.KeyReleaseEvent()

    def wheelEvent(self, ev):
        self._wheel_delta += ev.angleDelta().y()
        if self._wheel_delta >= 120:
            self._Iren.MouseWheelForwardEvent()
            self._wheel_delta = 0
        elif self._wheel_delta <= -120:
            self._Iren.MouseWheelBackwardEvent()
            self._wheel_delta = 0


# keysym tables from VTK's QVTKRenderWindowInteractor.py
_KEYSYMS_FOR_ASCII = (
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    "Tab",
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    "space",
    "exclam",
    "quotedbl",
    "numbersign",
    "dollar",
    "percent",
    "ampersand",
    "quoteright",
    "parenleft",
    "parenright",
    "asterisk",
    "plus",
    "comma",
    "minus",
    "period",
    "slash",
    "0",
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "7",
    "8",
    "9",
    "colon",
    "semicolon",
    "less",
    "equal",
    "greater",
    "question",
    "at",
    "A",
    "B",
    "C",
    "D",
    "E",
    "F",
    "G",
    "H",
    "I",
    "J",
    "K",
    "L",
    "M",
    "N",
    "O",
    "P",
    "Q",
    "R",
    "S",
    "T",
    "U",
    "V",
    "W",
    "X",
    "Y",
    "Z",
    "bracketleft",
    "backslash",
    "bracketright",
    "asciicircum",
    "underscore",
    "quoteleft",
    "a",
    "b",
    "c",
    "d",
    "e",
    "f",
    "g",
    "h",
    "i",
    "j",
    "k",
    "l",
    "m",
    "n",
    "o",
    "p",
    "q",
    "r",
    "s",
    "t",
    "u",
    "v",
    "w",
    "x",
    "y",
    "z",
    "braceleft",
    "bar",
    "braceright",
    "asciitilde",
    "Delete",
)

_KEYSYMS = {
    Qt.Key.Key_Backspace: "BackSpace",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Backtab: "Tab",
    Qt.Key.Key_Clear: "Clear",
    Qt.Key.Key_Return: "Return",
    Qt.Key.Key_Enter: "Return",
    Qt.Key.Key_Shift: "Shift_L",
    Qt.Key.Key_Control: "Control_L",
    Qt.Key.Key_Alt: "Alt_L",
    Qt.Key.Key_Pause: "Pause",
    Qt.Key.Key_CapsLock: "Caps_Lock",
    Qt.Key.Key_Escape: "Escape",
    Qt.Key.Key_Space: "space",
    Qt.Key.Key_PageUp: "Prior",
    Qt.Key.Key_PageDown: "Next",
    Qt.Key.Key_End: "End",
    Qt.Key.Key_Home: "Home",
    Qt.Key.Key_Left: "Left",
    Qt.Key.Key_Up: "Up",
    Qt.Key.Key_Right: "Right",
    Qt.Key.Key_Down: "Down",
    Qt.Key.Key_Select: "Select",
    Qt.Key.Key_Execute: "Execute",
    Qt.Key.Key_SysReq: "Snapshot",
    Qt.Key.Key_Insert: "Insert",
    Qt.Key.Key_Delete: "Delete",
    Qt.Key.Key_Help: "Help",
    Qt.Key.Key_0: "0",
    Qt.Key.Key_1: "1",
    Qt.Key.Key_2: "2",
    Qt.Key.Key_3: "3",
    Qt.Key.Key_4: "4",
    Qt.Key.Key_5: "5",
    Qt.Key.Key_6: "6",
    Qt.Key.Key_7: "7",
    Qt.Key.Key_8: "8",
    Qt.Key.Key_9: "9",
    Qt.Key.Key_A: "a",
    Qt.Key.Key_B: "b",
    Qt.Key.Key_C: "c",
    Qt.Key.Key_D: "d",
    Qt.Key.Key_E: "e",
    Qt.Key.Key_F: "f",
    Qt.Key.Key_G: "g",
    Qt.Key.Key_H: "h",
    Qt.Key.Key_I: "i",
    Qt.Key.Key_J: "j",
    Qt.Key.Key_K: "k",
    Qt.Key.Key_L: "l",
    Qt.Key.Key_M: "m",
    Qt.Key.Key_N: "n",
    Qt.Key.Key_O: "o",
    Qt.Key.Key_P: "p",
    Qt.Key.Key_Q: "q",
    Qt.Key.Key_R: "r",
    Qt.Key.Key_S: "s",
    Qt.Key.Key_T: "t",
    Qt.Key.Key_U: "u",
    Qt.Key.Key_V: "v",
    Qt.Key.Key_W: "w",
    Qt.Key.Key_X: "x",
    Qt.Key.Key_Y: "y",
    Qt.Key.Key_Z: "z",
    Qt.Key.Key_Asterisk: "asterisk",
    Qt.Key.Key_Plus: "plus",
    Qt.Key.Key_Bar: "bar",
    Qt.Key.Key_Minus: "minus",
    Qt.Key.Key_Period: "period",
    Qt.Key.Key_Slash: "slash",
    Qt.Key.Key_F1: "F1",
    Qt.Key.Key_F2: "F2",
    Qt.Key.Key_F3: "F3",
    Qt.Key.Key_F4: "F4",
    Qt.Key.Key_F5: "F5",
    Qt.Key.Key_F6: "F6",
    Qt.Key.Key_F7: "F7",
    Qt.Key.Key_F8: "F8",
    Qt.Key.Key_F9: "F9",
    Qt.Key.Key_F10: "F10",
    Qt.Key.Key_F11: "F11",
    Qt.Key.Key_F12: "F12",
    Qt.Key.Key_F13: "F13",
    Qt.Key.Key_F14: "F14",
    Qt.Key.Key_F15: "F15",
    Qt.Key.Key_F16: "F16",
    Qt.Key.Key_F17: "F17",
    Qt.Key.Key_F18: "F18",
    Qt.Key.Key_F19: "F19",
    Qt.Key.Key_F20: "F20",
    Qt.Key.Key_F21: "F21",
    Qt.Key.Key_F22: "F22",
    Qt.Key.Key_F23: "F23",
    Qt.Key.Key_F24: "F24",
    Qt.Key.Key_NumLock: "Num_Lock",
    Qt.Key.Key_ScrollLock: "Scroll_Lock",
}
