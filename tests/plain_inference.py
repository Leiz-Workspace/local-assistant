"""The product inference without tool calls: a turn takes the plain answer path."""

from apps.harness.inference import ProductInference


class PlainProductInference(ProductInference):
    """A real ProductInference whose turns never run the agent loop."""

    agent_call = None
