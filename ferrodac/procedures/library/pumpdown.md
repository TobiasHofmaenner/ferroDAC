{% if ok -%}
**{{ instance.name }}**, started {{ event.t | dt }}: the pressure fell from
{{ p_start | sci }} mbar to below {{ threshold | sci }} mbar in
**{{ dt_s | duration }}** ({{ p_end | sci }} mbar at {{ t_end | dt("%H:%M:%S") }}).

![{{ instance.name }}: pressure during pump-down]({{ plot }})
{%- else -%}
**{{ instance.name }}**, started {{ event.t | dt }}: the pressure did **not** fall
below {{ params.threshold | sci }} mbar
{%- if timeout_s %} within {{ timeout_s | duration }}{% else %} within the watch window{% endif %}.
{%- endif %}
