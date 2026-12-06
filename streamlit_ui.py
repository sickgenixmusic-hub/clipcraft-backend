import streamlit as st
import requests
import os

st.set_page_config(page_title="AI Video Clipper & SEO", page_icon="🎬", layout="centered")

st.title("🎬 AI YouTube Clipper & SEO Generator")
st.markdown("Paste a YouTube link below to automatically generate viral short clips with styled captions and SEO metadata.")

# Input field for YouTube URL
youtube_url = st.text_input("🔗 Enter YouTube Video URL:", placeholder="https://www.youtube.com/watch?v=...")

if st.button("🚀 Generate Clips"):
    if youtube_url:
        with st.spinner("⏳ Processing video, extracting highlights, and burning captions... Please wait."):
            try:
                # Send request to FastAPI backend
                response = requests.post(
                    "http://127.0.0.1:8000/api/process-video",
                    json={"url": youtube_url}
                )
                
                if response.status_code == 200:
                    data = response.json()
                    st.success("🎉 All clips have been generated successfully!")
                    
                    st.write(f"**Total Clips Generated:** {data.get('total_clips')}")
                    
                    # Display all generated clips on screen
                    captioned_clips = data.get("captioned_clips", [])
                    for i, clip_path in enumerate(captioned_clips, 1):
                        st.markdown(f"### ✂️ Clip {i}")
                        if os.path.exists(clip_path):
                            st.video(clip_path)
                            # Download button for each clip
                            with open(clip_path, "rb") as file:
                                st.download_button(
                                    label=f"📥 Download Clip {i}",
                                    data=file,
                                    file_name=f"clip_{i}_captioned.mp4",
                                    mime="video/mp4"
                                )
                        else:
                            st.info(f"File saved at: {clip_path}")
                else:
                    err_detail = response.json().get('detail', 'Unknown error')
                    st.error(f"❌ Error occurred: {err_detail}")
                    
            except Exception as e:
                st.error(f"❌ Could not connect to the backend. Make sure your FastAPI server is running! ({e})")
    else:
        st.warning("⚠️ Please enter a valid YouTube URL first.")