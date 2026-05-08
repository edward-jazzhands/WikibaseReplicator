import json
import logging
import sys

import structlog
from structlog.dev import RichTracebackFormatter
from structlog.typing import EventDict, WrappedLogger

from usr_config import CFG

log_mapping = logging.getLevelNamesMapping()
log_level = CFG.log_level.upper()



# ╔═══════════════════════╗
# ║   Custom Processors   ║
# ╚═══════════════════════╝


def _ordered_json_renderer(
    _logger: WrappedLogger, _method: str, event_dict: EventDict
) -> str:
    """Render event dict as JSON with a guaranteed key order.
    Used for logging in production."""

    order_list = ("timestamp", "level", "event")
    ordered = {key: event_dict.pop(key) for key in order_list if key in event_dict}

    # remaining keys follow in insertion order:
    ordered.update(event_dict)

    # default=str converts anything non-serializable to its string representation:
    return json.dumps(ordered, default=str)


#? EXPLANATION OF BELOW CODE

# `wrap_for_formatter` is just a processor that converts the structlog event dict into 
# a specially formatted `logging.LogRecord`** and then calls the underlying stdlib logger 
# with it. That LogRecord then travels through the normal stdlib machinery -- and whatever
# handler is attached to the root logger picks it up. In this setup, that handler has the 
# `ProcessorFormatter` as its formatter, using the dev.ConsoleRenderer.

# So the connection is indirect -- it's just the normal stdlib handler chain:

# structlog.get_logger().info("foo"):
#   -> structlog pipeline runs (pre_chain processors)
#   -> wrap_for_formatter converts event dict -> LogRecord
#   -> hands to stdlib's root logger
#   -> root logger's handler picks it up (your StreamHandler)
#   -> StreamHandler calls its formatter: your ProcessorFormatter instance
#   -> ProcessorFormatter sees this is a structlog record, skips foreign_pre_chain
#   -> runs processors (remove_processors_meta + ConsoleRenderer)
#   -> outputs

# vs the foreign path:

# logging.getLogger("httpx").info("foo"):
#   -> goes straight to stdlib root logger
#   -> same StreamHandler, same ProcessorFormatter instance
#   -> ProcessorFormatter sees this is a foreign record, runs foreign_pre_chain first
#   -> then runs processors (remove_processors_meta + ConsoleRenderer)
#   -> outputs

# Thus they use the same formatter because both paths hit the same root logger handler.


pre_chain = [
    structlog.stdlib.add_log_level,
    structlog.processors.TimeStamper(fmt="iso"),
]
exception_formatter = (
    RichTracebackFormatter(show_locals=False)
    if CFG.print_tracebacks
    else lambda sio, exc_info: None
)

if CFG.env_type == "development":
    stndlib_handler_processors = [
        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
        structlog.dev.ConsoleRenderer(
            colors=True,
            exception_formatter=exception_formatter,
        ),
    ]
elif CFG.env_type == "production":
    stndlib_handler_processors = [
        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
        _ordered_json_renderer,
    ]
else:
    raise RuntimeError("CFG.env_type is not set to 'development' or 'production'")


handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(
    structlog.stdlib.ProcessorFormatter(
        processors=stndlib_handler_processors,
        foreign_pre_chain=pre_chain,
        # the foreign_pre_chain will get run whenver a record arrives without having
        # gone through structlog's pipeline. Structlog knows this due to using the
        # wrap_for_formatter processor (below) for its own logs. Standard lib logs
        # don't have em, so they get the pre_chain. Our own logs already have the
        # pre_chain, so they don't need it.
    )
)

root_logger = logging.getLogger()
root_logger.handlers = [handler]
root_logger.setLevel(log_level)


callsite_parameters = [
    structlog.processors.CallsiteParameter.FUNC_NAME,
    structlog.processors.CallsiteParameter.LINENO,
    structlog.processors.CallsiteParameter.FILENAME,
]

structlog.configure(
    processors=[
        *pre_chain,
        structlog.processors.CallsiteParameterAdder(parameters=callsite_parameters),
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        # wrap_for_formatter has to be the last processor in structlog.configure(). 
        # It's the handoff signal. It tells ProcessorFormatter "this record already 
        # went through the structlog pipeline, don't run foreign_pre_chain on it again."
    ],
    # .................................................................................
    # When you call structlog.get_logger(), structlog needs to create an underlying logger 
    # object to actually do the output. Without this, it uses its own PrintLogger. With 
    # LoggerFactory(), it instead creates a stdlib logging.Logger under the hood -- which 
    # is what allows wrap_for_formatter to hand off into the stdlib pipeline. Without this, 
    # the two paths never converge.
    logger_factory=structlog.stdlib.LoggerFactory(),
    # .................................................................................
    # Structlog resolves its configuration lazily on first use. This flag freezes the bound 
    # logger after that first resolution so the processor chain doesn't get re-evaluated on 
    # every single log call. It's a performance optimisation. The tradeoff is that if you 
    # reconfigure structlog after first use, already-cached loggers won't see the change -- 
    # which is usually fine in production but can bite you in tests, which is why test 
    # setups often set it to False.
    cache_logger_on_first_use=True,
    # .................................................................................
    # This defines the API you get back from structlog.get_logger(). 
    # make_filtering_bound_logger generates a BoundLogger subclass that drops log 
    # calls below the given level before they even enter the processor chain -- no 
    # event dict gets built, no processors run. This is faster than relying on a 
    # filter_by_level processor to do the same job inside the pipeline and is the
    # modern recommended way to do this.
    #? We we dont use structlog.stdlib.BoundLogger here?
    # make_filtering_bound_logger is sufficient here even though we're routing through
    # the stdlib pipeline. The stdlib handoff is handled entirely by LoggerFactory 
    # (which creates a stdlib logger under the hood) and wrap_for_formatter (which 
    # converts the event dict into a LogRecord). wrapper_class has no role in that 
    # handoff -- it only controls the API surface of the logger returned by 
    # structlog.get_logger() and how early log calls get filtered out.
    wrapper_class=structlog.make_filtering_bound_logger(log_mapping[log_level]),
)

