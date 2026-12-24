#!/usr/bin/python3

import streamlit as st
from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
import dataframe_funcs_pl as dff
import pl_helpers2 as pl_helpers
import helpers_pl
import polars as pl
import dia_compute_pl as dia_compute
import multi_pdf as mpdf
import layout_helper_pl as lh
import bokeh_charts
import echarts_charts
import streamlit_bokeh_component as st_bokeh
from config import Config
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import os
import time
from contextlib import contextmanager

# Widget key for the metric selector - Select All/Deselect All write the
# selection straight into session state before the widget renders.
METRIC_PILLS_KEY = 'overview_metric_pills'
# from wfork_streamlit_profiler import Profiler
# example with Profiler:

sar_structure = []
os_details = ""
file_chosen = ""


class _Perf:
    def __init__(self) -> None:
        self.timings: dict[str, float] = {}
        self.counts: dict[str, int] = {}

    @contextmanager
    def phase(self, name: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - start
            self.timings[name] = self.timings.get(name, 0.0) + elapsed
            self.counts[name] = self.counts.get(name, 0) + 1

    def add(self, name: str, seconds: float) -> None:
        self.timings[name] = self.timings.get(name, 0.0) + float(seconds)
        self.counts[name] = self.counts.get(name, 0) + 1

    def summary_rows(self) -> list[dict]:
        rows: list[dict] = []
        for name, total_s in sorted(self.timings.items(), key=lambda kv: kv[1], reverse=True):
            count = self.counts.get(name, 0)
            avg_ms = (total_s / count * 1000.0) if count else 0.0
            rows.append({"phase": name, "count": count, "total_s": total_s, "avg_ms": avg_ms})
        return rows


@contextmanager
def _noop_phase():
    yield


def _timed_final_results(*args, **kwargs):
    start = time.perf_counter()
    phase_timings: dict[str, float] = {}
    result = dia_compute.final_results(*args, phase_timings=phase_timings, **kwargs)
    elapsed = time.perf_counter() - start
    return result, elapsed, phase_timings

def _thread_wrapper(ctx, func, *args, **kwargs):
    """Wrapper to attach Streamlit's script context to threads in a pool"""
    if ctx is not None:
        add_script_run_ctx(ctx=ctx)
    return func(*args, **kwargs)

def cleanup_chart_memory():
    """Force garbage collection and clear chart-related session state"""
    # Remove chart data from session state
    keys_to_remove = [key for key in st.session_state.keys() 
                      if any(x in key for x in ['_obj', '_chart', 'collect_list', '_pdf'])]
    for key in keys_to_remove:
        st.session_state.pop(key, None)
    
    # Force garbage collection to free memory
    gc.collect()

@st.fragment
def build_overview_stats_csv(filtered_collect_list):
    """Build a CSV holding the statistics (df_describe) of every displayed data
    set. Mirrors the on-screen "Statistics for X" tables: one wide block per
    data set (statistic rows x metric columns), each prefixed with the data-set
    name and separated by a blank line so multi-device exports stay unambiguous.
    """
    blocks = []
    for item in filtered_collect_list:
        d = item[0]
        header = d.get('header', '')
        sub_title = d.get('sub_title', '')
        desc = d.get('df_describe')
        if desc is None or isinstance(desc, int):
            # statistics disabled or not computed for this data set
            continue

        label = header if sub_title in (None, '', 'all') else f"{header} - {sub_title}"
        if isinstance(desc, pl.DataFrame):
            # Polars describe(): first column is the statistic name, rest metrics.
            table_csv = desc.write_csv().rstrip('\n')
        else:
            # Pandas describe(): index holds the statistic name, columns metrics.
            table_csv = desc.to_csv(index_label='statistic').rstrip('\n')
        blocks.append(f"{label}\n{table_csv}")

    return ("\n\n".join(blocks) + "\n").encode('utf-8')


def _bokeh_chart(item_dict, restart_headers, os_details, font_size, width, height, title):
    """(html, figure) of an item: the one computed with the results when Bokeh
    is the chart library, else built now - for the Bokeh view or a PDF - and
    kept on the item dict, which lives in st.session_state across reruns."""
    precomputed = item_dict.get('precomputed_chart')
    if not precomputed:
        precomputed = bokeh_charts.overview_v1(
            item_dict['df'], restart_headers, os_details,
            font_size=font_size, width=width, height=height, title=title,
            embed_html=not getattr(Config, 'use_streamlit_bokeh_component', False),
        )
        item_dict['precomputed_chart'] = precomputed
    return precomputed


def _show_echarts(item_dict, restart_headers, os_details, font_size, height, title, key):
    echarts_charts.show(
        echarts_charts.metrics(item_dict['df'], restart_headers, os_details, title=title, font_size=font_size),
        height, key=key,
    )


def _cached_figure_json(item_dict, bokeh_fig):
    """Serialize a Bokeh figure to JSON once and cache it on the item dict.

    The item dicts live in st.session_state across reruns, so this turns the
    GIL-bound json.dumps(json_item(...)) into a one-time cost instead of paying
    it on every tab click / rerun. A fresh compute creates new dicts (no cached
    key), so the cache invalidates naturally when the figure changes.
    """
    fig_json = item_dict.get('_bokeh_json')
    if fig_json is None:
        fig_json = st_bokeh.serialize_figure(bokeh_fig)
        item_dict['_bokeh_json'] = fig_json
    return fig_json


def render_metric_section_fragment(header, metric_items, sar_file_name, restart_headers,
                                 os_details, font_size, width, height, statistics,
                                 show_manpages, create_multi_pdf, chart_lib="ECharts"):
    """
    Isolate each metric group in a fragment. The caller draws the card with
    the title around it.
    When a tab is switched, Streamlit only reruns this specific function, 
    making the UI instant even with dozens of other diagrams on the page.
    """
    if len(metric_items) == 1:
        # Case 1: Single device metric
        item_dict = metric_items[0][0]
        df_chart = item_dict['df']
        device_num = item_dict['device_num']
        sub_title = item_dict['sub_title']
        dup_bool = item_dict['dup_bool']
        dup_check = item_dict['dup_check']
        df_describe = item_dict['df_describe']
        df_stat  = item_dict['df_stat']
        metrics = item_dict['metrics']
        restart_index = item_dict.get('restart_index', [])
        
        chart_title = f"{header}"

        tabs_key = f"tabs_{sar_file_name}_{helpers_pl.validate_convert_names(header)}"
        tab1, tab2, tab3, tab4 = st.tabs(
            ["📈 Chart", "🗃 Data", " 📔 man pages", " 📊 PDF"], 
            on_change="rerun", key=tabs_key
        )
        
        with tab1:
            if tab1.open:
                if sub_title == 'all':
                    st.markdown(f'###### all of {device_num}')
                if chart_lib == "ECharts":
                    _show_echarts(item_dict, restart_headers, os_details, font_size, height, chart_title,
                        key=f"echarts_{sar_file_name}_{helpers_pl.validate_convert_names(header)}_{helpers_pl.validate_convert_names(str(sub_title))}")
                elif (chart := _bokeh_chart(item_dict, restart_headers, os_details, font_size, width, height, chart_title)) and \
                        getattr(Config, 'use_streamlit_bokeh_component', False) and chart[1] is not None:
                    chart_html, bokeh_fig = chart
                    ok = st_bokeh.streamlit_bokeh(
                        bokeh_fig, width="stretch",
                        figure_json=_cached_figure_json(item_dict, bokeh_fig),
                        key=f"bokeh_{sar_file_name}_{helpers_pl.validate_convert_names(header)}_{helpers_pl.validate_convert_names(str(sub_title))}",
                    )
                    if not ok:
                        if not chart_html:
                            chart_html = bokeh_charts.embed_figure_html(bokeh_fig)
                        st.components.v1.html(chart_html, height=height + 100, scrolling=True)
                else:
                    chart_html, bokeh_fig = chart
                    if not chart_html:
                        chart_html = bokeh_charts.embed_figure_html(bokeh_fig)
                    st.components.v1.html(chart_html, height=height + 100, scrolling=True)
        
        with tab2:
            if tab2.open and statistics:
                st.markdown(f'###### Sar Data for {header}')
                st.dataframe(helpers_pl.style_restart_rows(df_stat, restart_index), width='stretch')
                if dup_bool:
                    st.warning('Be aware that your data contains multiple indexes')
                    st.dataframe(dup_check, width='stretch')
                st.markdown(f'###### Statistics for {header}')
                st.dataframe(df_describe, width='stretch')
        
        with tab3:
            if tab3.open and show_manpages:
                helpers_pl.metric_popover(metrics)
        
        with tab4:
            if tab4.open:
                if create_multi_pdf:
                    st.info("ℹ️ Chart will be included in the combined PDF at the bottom.")
                else:
                    pdf_name = f"{sar_file_name}_{helpers_pl.validate_convert_names(header)}.pdf"
                    pdf_key = f"pdf_{sar_file_name}_{helpers_pl.validate_convert_names(header)}"
                    bokeh_fig = _bokeh_chart(item_dict, restart_headers, os_details, font_size, width, height, chart_title)[1]
                    lh.pdf_download_bokeh(bokeh_fig, pdf_name, key=pdf_key)

    else:
        # Case 2: Metric with multiple sub-devices (e.g. Individual CPUs)
        for counter, subitem in enumerate(metric_items):
            subitem_dict = subitem[0]
            df_chart = subitem_dict['df']
            device_num = subitem_dict.get('device_num', '')
            dup_bool = subitem_dict['dup_bool']
            dup_check = subitem_dict['dup_check']
            df_describe = subitem_dict['df_describe']
            df_stat  = subitem_dict['df_stat']
            title = subitem_dict['title']
            sub_title = subitem_dict['sub_title']
            metrics = subitem_dict['metrics']
            restart_index = subitem_dict.get('restart_index', [])

            chart_title = f"{header} {sub_title}" if sub_title else f"{header}"

            tabs_key = f"tabs_{sar_file_name}_{helpers_pl.validate_convert_names(header)}_{helpers_pl.validate_convert_names(str(sub_title))}"
            tab1, tab2, tab3, tab4 = st.tabs(
                ["📈 Chart", "🗃 Data", " 📔 man pages", " 📊 PDF"], 
                on_change="rerun", key=tabs_key
            )
            
            with tab1:
                if tab1.open:
                    if chart_lib == "ECharts":
                        _show_echarts(subitem_dict, restart_headers, os_details, font_size, height, chart_title,
                            key=f"echarts_{sar_file_name}_{helpers_pl.validate_convert_names(header)}_{helpers_pl.validate_convert_names(str(sub_title))}_{counter}")
                    elif (chart := _bokeh_chart(subitem_dict, restart_headers, os_details, font_size, width, height, chart_title)) and \
                            getattr(Config, 'use_streamlit_bokeh_component', False) and chart[1] is not None:
                        chart_html, bokeh_fig = chart
                        ok = st_bokeh.streamlit_bokeh(
                            bokeh_fig, width="stretch",
                            figure_json=_cached_figure_json(subitem_dict, bokeh_fig),
                            key=f"bokeh_{sar_file_name}_{helpers_pl.validate_convert_names(header)}_{helpers_pl.validate_convert_names(str(sub_title))}_{counter}",
                        )
                        if not ok:
                            if not chart_html:
                                chart_html = bokeh_charts.embed_figure_html(bokeh_fig)
                            st.components.v1.html(chart_html, height=height + 100, scrolling=True)
                    else:
                        chart_html, bokeh_fig = chart
                        if not chart_html:
                            chart_html = bokeh_charts.embed_figure_html(bokeh_fig)
                        st.components.v1.html(chart_html, height=height + 100, scrolling=True)
            
            with tab2:
                if tab2.open:
                    st.markdown(f'###### Sar Data for {sub_title if sub_title else title}')
                    st.dataframe(helpers_pl.style_restart_rows(df_stat, restart_index), width='stretch')
                    if dup_bool:
                        st.warning('Be aware that your data contains multiple indexes')
                        st.dataframe(dup_check, width='stretch')
                    st.markdown(f'###### Statistics for {sub_title if sub_title else title}')
                    st.dataframe(df_describe, width='stretch')
                    
            with tab3:
                if tab3.open and show_manpages:
                    helpers_pl.metric_popover(metrics)
                    
            with tab4:
                if tab4.open:
                    if create_multi_pdf:
                        st.info("ℹ️ Chart is included in the combined PDF.")
                    else:
                        pdf_name = f"{sar_file_name}_{helpers_pl.validate_convert_names(f'{header}_{sub_title}')}.pdf"
                        pdf_key = f"pdf_{sar_file_name}_{helpers_pl.validate_convert_names(header)}_{helpers_pl.validate_convert_names(str(sub_title))}"
                        bokeh_fig = _bokeh_chart(subitem_dict, restart_headers, os_details, font_size, width, height, chart_title)[1]
                        lh.pdf_download_bokeh(bokeh_fig, pdf_name, key=pdf_key)

def show_dia_overview(username: str, sar_file_col: st.delta_generator.DeltaGenerator,
         sar_file: str, df: pl.DataFrame, os_details: str):
    global file_chosen
    # Clear session state and free memory ONLY if the file has changed
    if sar_file != file_chosen:
        cleanup_chart_memory()
        file_chosen = sar_file
    
    st.subheader('Overview of important metrics from SAR data')
    
    multi_pdf_chart_field = []
    st.space("small")
    col1, col2, *_ = lh.create_columns(4, [0, 1, 1, 1])
    if sar_file != file_chosen:
        file_chosen = sar_file
    sar_file_name = sar_file
    sar_file = f'{Config.upload_dir}/{username}/{sar_file}'
    headers = pl_helpers.get_headers(df)
    restart_headers = pl_helpers.get_restart_headers(df)
    initial_aliases = ['CPU', 'Kernel tables', 'Load', 'Memory utilization',
    'Swap utilization']
    full_alias_d = helpers_pl.translate_headers(headers)
    full_alias_l = list(full_alias_d.values())
    full_alias_l.sort(reverse=True)
    sel_field = []
    show_manpages = 1
    statistics = 1

    @st.fragment
    def metric_expander(initial_aliases: list, full_alias_l: list):
        col1, _ = st.columns([0.8, 0.2])
        col1.markdown("##### Select which metrics to display")
        h_expander = col1.expander(label='Choose SAR Metrics', expanded=True, type="compact")
        # Ascending order: the old checkbox grid rendered - and therefore
        # returned - the aliases this way, and the order of the result drives
        # the order the diagrams appear in further down (sel_order_map).
        options = sorted(full_alias_l)
        # Seed the selection once instead of passing default=: combining a
        # default with Select All/Deselect All (which write straight into
        # session state) makes Streamlit log a duplicate-state warning.
        if METRIC_PILLS_KEY not in st.session_state:
            st.session_state[METRIC_PILLS_KEY] = [
                a for a in options if a in initial_aliases
            ]
        with h_expander:
            col5, col6 = st.columns(2)
            if col5.button('Select All', help="""Be cautious with this option. It will select all metrics
            and can lead to a large time delay since a lot of diagrams may be created"""):
                st.session_state[METRIC_PILLS_KEY] = options[:]
            if col6.button('Deselect All'):
                st.session_state[METRIC_PILLS_KEY] = []
            st.markdown('***')
            selected = st.pills(
                'Choose SAR Metrics',
                options,
                selection_mode='multi',
                label_visibility='collapsed',
                key=METRIC_PILLS_KEY,
            )
        # st.pills hands back the click order - restore the stable one.
        chosen = set(selected or [])
        return [a for a in options if a in chosen]

    sel_field = metric_expander(initial_aliases, full_alias_l)

    # pdfs,  pick time frame, diagram style
    @st.fragment
    def change_time_and_dia(df, headers):
        st.space()
        st.markdown("##### Change Start/End Time and Diagram Properties and handle PDF creation**")
        col1, _ = st.columns([0.8, 0.2])
        this_container = col1.container(border=False)
        df_len = 0
        tmp_dict = {}
        create_multi_pdf = 0
        create_csv = 0
        toggle_col1, toggle_col2 = this_container.columns(2)
        if toggle_col1.toggle('Create PDF from all diagrams', wrap=True,
                help='Create a PDF from all diagrams'):
            create_multi_pdf = 1
        if toggle_col2.toggle('Generate csv for all statistical data', wrap=True,
                help='Generate a CSV containing the statistics of every displayed data set'):
            create_csv = 1
        this_container.markdown("###### Set time frame")
        col1, col2, col3 = this_container.columns([0.2, 0.2, 0.6])

        for entry in headers:
            # findout longest hour range if in rare cases it
            # differs since a new device occured after reboot (persistent
            # rules network device)
            date_df = pl_helpers.get_data_frames_from_header([entry], df)
            date_df = date_df.sort('date').unique('date')
            hours = dff.translate_dates_into_list(date_df)
            if not hours:
                continue
            if len(hours) >= df_len:
                tmp_dict[df_len] = entry
                df_len = len(hours)
            if date_df is not None:
                start_box = col1.empty()
                end_box = col2.empty()
                hours = dff.translate_dates_into_list(date_df)
                start = start_box.selectbox('Choose Start Time', hours, index=0,)
                time_len = len(hours) - hours.index(start) -1
                end = end_box.selectbox('Choose End Time',hours[hours.index(start):],
                    index=time_len)
            break

        this_container.space("small")
        this_container.markdown("###### Customize Diagrams")
        col1, col2, col3 = this_container.columns([0.2, 0.2, 0.6])
        col1.space(), col2.space()
        width, height = helpers_pl.diagram_expander('Diagram Width',
            'Diagram Height', col1)
        font_size = helpers_pl.font_expander(12, "Change Axis Font Size", "font size", col2)
        return create_multi_pdf, create_csv, start, end, width, height, font_size


    create_csv = 0
    if sel_field:
        create_multi_pdf, create_csv, start, end, width, height, font_size = change_time_and_dia(df, headers)

    this_container = st.container(border=False)
    this_container.space("small")
    col1, col2, col3, col4, col5 = this_container.columns([0.15, 0.1, 0.15, 0.15, 0.45])
    # outside the fragment above: a change has to redraw all diagrams.
    # ECharts draws in the browser; Bokeh figures are then built only for PDFs.
    chart_lib = col5.radio("Chart Library", ["ECharts", "Bokeh"], index=0,
        key="dia_overview_chart_lib", horizontal=True)
    st.markdown('<div id="show-diagrams-section"></div>', unsafe_allow_html=True)
    show_state_key = f"dia_overview_show_{sar_file_name}"
    perf_toggle_key = f"dia_overview_perf_{sar_file_name}"
    perf_result_key = f"dia_overview_perf_result_{sar_file_name}"
    
    if show_state_key not in st.session_state:
        st.session_state[show_state_key] = False
    if perf_toggle_key not in st.session_state:
        st.session_state[perf_toggle_key] = False

    # Default settings: Statistics and Man pages always on
    statistics = 1
    show_manpages = 1

    # Optional: lightweight timing breakdown to find bottlenecks
    # Shown only if Config has debug enabled
    if hasattr(Config, 'debug') and Config.debug:
        st.session_state[perf_toggle_key] = col3.toggle(
            'Profile run',
            value=st.session_state[perf_toggle_key],
            help='Collects a timing breakdown for the diagram calculation/rendering.',
            wrap=True,
        )
    else:
        st.session_state[perf_toggle_key] = False

    # Go to bottom link in its own column next to the toggle
    col4.markdown(
        """
        <div style="padding-top: 0.5rem;">
            <a href="#bottom-section" 
               style="text-decoration: none;">
                ⬇️ Go to bottom
            </a>
        </div>
        """,
        unsafe_allow_html=True
    )

    # wrap=True: since Streamlit 1.63 a control placed directly in a column
    # no longer wraps its label but ellipsizes it - 'Show Diagrams' turned
    # into 'Show Diagr...' in this 15%-wide column.
    submitted = col1.button('Show Diagrams', wrap=True)
    if submitted:
        st.session_state[show_state_key] = True
    if col2.button('Clear', wrap=True):
        st.session_state[show_state_key] = False
        st.session_state.pop(perf_result_key, None)
        st.rerun()
    st.space("medium")
    # Check data size and warn user about memory implications
    # Calculate actual DataFrame memory size
    if hasattr(df, 'estimated_size'):
        # Polars DataFrame
        df_size_mb = df.estimated_size() / (1024 * 1024)
    else:
        # Pandas DataFrame or fallback - estimate based on row count and columns
        df_size_mb = (len(df) * len(df.columns) * 8) / (1024 * 1024)  # Rough estimate: 8 bytes per value
    
    num_metrics_selected = len(sel_field) if sel_field else 0
    
    if df_size_mb > 50 and num_metrics_selected > 70:
        st.warning(f"""⚠️ **Large Dataset Warning**: You have selected {num_metrics_selected} metrics from a {df_size_mb:.1f}MB dataset.
        
This may consume significant browser memory (potentially 5-15 GB). 

**Browser Memory Issue**: Once browser memory goes high, it may NOT decrease even after selecting fewer metrics or refreshing the page.

**If experiencing high memory (>5GB)**:
1. **Close this browser tab completely** (Ctrl+W or right-click → Close Tab)
2. **Open a new tab** and navigate back to the app
3. This forces the browser to release all accumulated memory

**Recommendations**:
- **Reduce metrics**: Select fewer metrics (5-10 recommended for large files)
- **Limit time range**: Use the time frame selector below to analyze smaller periods
- **Use "Detailed Metrics View"**: Better for analyzing specific metrics from large files
        """)
    
    if sel_field:
        col1, _ = st.columns([0.8, 0.2])
        if submitted or st.session_state.get(show_state_key, False):
            # Get current Streamlit context to pass to worker threads
            ctx = get_script_run_ctx()
            # Create mapping to avoid st. calls in threads
            MAX_CHARTS = 50 if df_size_mb > 100 else 70
            
            if num_metrics_selected > MAX_CHARTS:
                st.error(f"""🛑 **Too Many Metrics Selected**: You selected {num_metrics_selected} metrics, but the limit is {MAX_CHARTS} for files of this size.
                
Please reduce your selection to {MAX_CHARTS} or fewer metrics to prevent browser memory issues.""")
                st.stop()
            
            with col1.container(border=False):
                sorted_df_dict = {}
                st_collect_list_pandas = st.session_state.get(
                    f"{sar_file_name}_collect_list_pandas", []
                )
                collect_list = st.session_state.get(f"{sar_file_name}_st_collect_list", [])
                def collect_results(result):
                    collect_list.append(result)
                title_list = [x[0]['title'] for x in collect_list] if st_collect_list_pandas else []
                perf = _Perf() if st.session_state.get(perf_toggle_key, False) else None
                
                with st.spinner(text='Please be patient until all graphs are constructed ...', show_time=True):
                    with (perf.phase('aliases + selection diff') if perf else _noop_phase()):
                        # PRE-CALCULATE ALL TRANSLATIONS HERE (Main Thread)
                        # This avoids the lock contention in @cache_data when called from threads
                        headers_trdict = helpers_pl.translate_aliases(sel_field, headers)
                        header_difference = [x for x in sel_field if x not in title_list]
                        remove_list = [x for x in title_list if x not in sel_field]
                        remove_set = set(remove_list)
                        new_headers_trdict = {key: headers_trdict[key] for key in header_difference if key in headers_trdict}
                        header_list = list(new_headers_trdict.values())
                        
                        # Pre-fetch alias -> header and header -> alias mappings
                        # to avoid calling cached functions inside threads
                        pure_to_alias = {v: k for k, v in new_headers_trdict.items()}
                        
                        # Also pre-fetch all header properties needed by workers
                        header_props_cache = {}
                        for h in header_list:
                            # We pre-resolve sub_device and other metadata once
                            header_props_cache[h] = {
                                'alias': pure_to_alias.get(h),
                                'sub_device_key': pl_helpers.get_sub_device_from_header(h)
                            }

                    with (perf.phase('polars.get_data_frames_from__headers') if perf else _noop_phase()):
                        df_list = pl_helpers.get_data_frames_from__headers(header_list, df, "header")

                    with (perf.phase('prepare_df_for_pandas (Parallel)') if perf else _noop_phase()):
                        # polars/pandas work here releases the GIL and scales well with
                        # more workers, so keep the default (large) pool.
                        with ThreadPoolExecutor() as executor:
                            # Pass the pre-resolved alias and sub-device key directly
                            # to avoid cache-locking in threads
                            f_prep = {
                                executor.submit(
                                    _thread_wrapper, 
                                    ctx, 
                                    dia_compute.prepare_df_for_pandas, 
                                    pl_df, 
                                    start, 
                                    end, 
                                    alias=header_props_cache.get(pl_df.columns[1], {}).get('alias'),
                                    sub_device_key=header_props_cache.get(pl_df.columns[1], {}).get('sub_device_key')
                                ): pl_df for pl_df in df_list
                            }
                            for future in as_completed(f_prep):
                                try:
                                    df_result = future.result()
                                    st_collect_list_pandas.append(df_result)
                                except Exception as e:
                                    st.error(f"Error processing header: {e}")
                    collect_list_pandas = [
                        item
                        for item in st_collect_list_pandas
                        if item and item[0]["title"] not in remove_set
                    ]
                    collect_list_titles = [item[0]['title'] for index, item in enumerate(collect_list)] if collect_list else []
                    with (perf.phase('final_results (executor total)') if perf else _noop_phase()):
                        # precompute_chart builds Bokeh models in pure Python, which is
                        # GIL-bound, so a ThreadPoolExecutor gave no real wall-clock speedup
                        # (~916ms serial vs ~968ms threaded) while building many figures
                        # concurrently inflated peak memory. Run serially: same speed, less
                        # memory, simpler. (The JSON serialization that *would* parallelize
                        # is deferred and cached at render time via _cached_figure_json.)
                        for outer_index in collect_list_pandas:
                            for inner_index in outer_index:
                                df = inner_index['df']
                                header = inner_index['title']
                                sub_title = inner_index['sub_title']
                                device_num = inner_index['device_num']
                                stats_pl = inner_index.get('stats_pl')
                                if header not in collect_list_titles:
                                    if perf:
                                        results, elapsed, phase_timings = _timed_final_results(
                                            df,
                                            header,
                                            statistics,
                                            os_details,
                                            restart_headers,
                                            font_size,
                                            width,
                                            height,
                                            show_manpages,
                                            device_num,
                                            sub_title,
                                            stats_pl=stats_pl,
                                            precompute_chart=chart_lib == "Bokeh"
                                        )
                                        collect_results(results)
                                        perf.add('final_results (per-task compute)', elapsed)
                                        for phase_name, seconds in phase_timings.items():
                                            perf.add(f"final_results.{phase_name}", seconds)
                                    else:
                                        results = dia_compute.final_results(
                                            df,
                                            header,
                                            statistics,
                                            os_details,
                                            restart_headers,
                                            font_size,
                                            width,
                                            height,
                                            show_manpages,
                                            device_num,
                                            sub_title,
                                            stats_pl=stats_pl,
                                            precompute_chart=chart_lib == "Bokeh"
                                        )
                                        collect_results(results)
                    filtered_collect_list = [x for x in collect_list if x[0]['title'] not in remove_set]

                    with (perf.phase('render.group_results') if perf else _noop_phase()):
                        # CRITICAL: Stable rendering order.
                        # Parallel execution returns results in random order. We must sort them
                        # to match the UI selection order (sel_field) and maintain device order.
                        # This prevents diagrams from jumping around when a tab is clicked.
                        sel_order_map = {alias: i for i, alias in enumerate(sel_field)}
                        filtered_collect_list.sort(key=lambda x: (
                            sel_order_map.get(x[0]['header'], 999),
                            str(x[0].get('sub_title', ''))
                        ))

                        for item in filtered_collect_list:
                            header = item[0]['header']
                            if header not in sorted_df_dict:
                                sorted_df_dict[header] = []
                            sorted_df_dict[header].append(item)

                    with (perf.phase('render.loop_total') if perf else _noop_phase()):
                        # Main rendering loop calling our isolated fragments
                        for key, items in sorted_df_dict.items():
                            # one card per metric; it holds all its devices
                            with st.card(key):
                                render_metric_section_fragment(
                                    key, items, sar_file_name, restart_headers, os_details, 
                                    font_size, width, height, statistics, show_manpages, 
                                    create_multi_pdf, chart_lib
                                )


                    st.session_state[f'{sar_file_name}_collect_list_pandas'] = collect_list_pandas
                    st.session_state[f'{sar_file_name}_st_collect_list'] = collect_list

                    if perf:
                        st.session_state[perf_result_key] = perf.summary_rows()

                    if st.session_state.get(perf_result_key):
                        with st.expander('Performance Breakdown', expanded=False, type="compact"):
                            st.caption('Timings are summed across the run. Focus on the top entries.')
                            st.dataframe(
                                pl.DataFrame(st.session_state[perf_result_key]),
                                width='stretch',
                                hide_index=True,
                            )
                    # cleanup old session state keys
                    session_collect_keys = [key for key in st.session_state.keys() if 'collect_list' in key]
                    for key in session_collect_keys:
                        if sar_file_name not in key:
                            st.session_state.pop(key)
                    if create_multi_pdf:
                        download_name = f"{sar_file_name}_diagrams.pdf"
                        multi_pdf_data_key = f"multi_pdf_bytes_{sar_file_name}"
                        
                        col1, col2 = st.columns([0.2, 0.8])
                        
                        # Use a button to trigger generation
                        if col1.button("Prepare Multi-PDF", key="prep_multi_pdf", 
                                       help="Click to generate the combined PDF. This may take a moment."):
                            # Create a progress bar for the export process
                            progress_bar = st.progress(0, text="Initializing PDF export...")
                            try:
                                # the Bokeh figures of all diagrams, built now if ECharts drew them
                                for pdf_header, pdf_items in sorted_df_dict.items():
                                    for pdf_item in pdf_items:
                                        item_dict = pdf_item[0]
                                        pdf_sub = item_dict.get('sub_title')
                                        pdf_title = f"{pdf_header} {pdf_sub}" if len(pdf_items) > 1 and pdf_sub else f"{pdf_header}"
                                        figure = _bokeh_chart(item_dict, restart_headers, os_details,
                                            font_size, width, height, pdf_title)[1]
                                        if figure is not None:
                                            multi_pdf_chart_field.append(figure)
                                temp_pdf = mpdf.create_multi_pdf_from_bokeh_figures(multi_pdf_chart_field, st_progress_bar=progress_bar)
                                progress_bar.empty() # Remove progress bar when done
                                
                                # Read the PDF data and store in session state
                                with open(temp_pdf, 'rb') as f:
                                    st.session_state[multi_pdf_data_key] = f.read()
                                
                                # Clean up the temp file
                                if os.path.exists(temp_pdf):
                                    os.remove(temp_pdf)
                                    
                                st.success("Multi-PDF is ready for download!")
                            except Exception as e:
                                st.error(f"Failed to generate Multi-PDF: {e}")
                                progress_bar.empty()

                        # Show download button if data is ready
                        if multi_pdf_data_key in st.session_state:
                            col2.download_button(
                                label="Download Multi-PDF",
                                data=st.session_state[multi_pdf_data_key],
                                file_name=download_name,
                                mime="application/pdf",
                                key="multi_pdf_download",
                                type="primary"
                            )
                        
                        # Clear chart objects from memory
                        multi_pdf_chart_field.clear()
                        del multi_pdf_chart_field
                        gc.collect()
                    else:
                        # Clear cached PDF if toggle is turned off
                        st.session_state.pop(f"multi_pdf_bytes_{sar_file_name}", None)

                    if create_csv:
                        csv_bytes = build_overview_stats_csv(filtered_collect_list)
                        st.download_button(
                            label="⬇️ Download statistics CSV",
                            data=csv_bytes,
                            file_name=f"{sar_file_name}_statistics.csv",
                            mime="text/csv",
                            key=f"stats_csv_download_{sar_file_name}",
                            type="primary",
                        )

                    st.markdown("___")
                    # Back to top link using HTML anchor without page refresh
                    st.markdown(
                        """
                        <a href="#show-diagrams-section" 
                           style="display: inline-block; padding: 0.25rem 0.75rem; 
                                  text-decoration: none;">
                            ⬆️ Back to top
                        </a>
                        """,
                        unsafe_allow_html=True
                    )
                    
                    # Target anchor for "Go to bottom"
                    st.markdown('<div id="bottom-section"></div>', unsafe_allow_html=True)

                    # Final cleanup: force garbage collection after all charts displayed
                    gc.collect()
